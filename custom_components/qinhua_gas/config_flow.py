"""Config flow for Qinghua Gas integration."""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    API_LAST_BALANCE,
    API_USER_CARD,
    API_USER_PROFILE,
    CONF_IS_PREPAID,
    CONF_LADDER_LEVEL_1,
    CONF_LADDER_LEVEL_2,
    CONF_LADDER_PRICE_1,
    CONF_LADDER_PRICE_2,
    CONF_LADDER_PRICE_3,
    CONF_OPENID,
    CONF_YEAR_LADDER_START,
    DOMAIN,
)
from .qhgas_api import QinhuaApiError, QinhuaAuthError, async_call, async_login
from .sensor import QinhuaGasCoordinator

_LOGGER = logging.getLogger(__name__)

DEFAULT_LADDER = {
    CONF_LADDER_LEVEL_1: 480.0,
    CONF_LADDER_LEVEL_2: 660.0,
    CONF_LADDER_PRICE_1: 2.18,
    CONF_LADDER_PRICE_2: 2.62,
    CONF_LADDER_PRICE_3: 3.27,
}

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Optional("card_id", default=""): str,
        vol.Required(CONF_OPENID): str,
    }
)


async def _probe(hass: HomeAssistant, card_id: str, openid: str) -> dict:
    """用 openid 真登录一次，顺便把卡号/户名/阶梯全部探测出来。

    配置流程里就把这几个值填好，用户后面只需要确认，不用再手抄气价。
    """
    session = async_get_clientsession(hass)
    auth = await async_login(session, openid)

    cards = await async_call(session, auth, API_USER_CARD, {"userId": openid})
    card_list = cards if isinstance(cards, list) else []
    if not card_list:
        raise QinhuaAuthError("该 openid 没有绑定任何燃气卡")

    if card_id:
        match = next(
            (c for c in card_list if str(c.get("cardId") or "") == card_id), None
        )
        if match is None:
            raise ValueError(f"卡号 {card_id} 不在该 openid 的绑定列表里")
    else:
        match = card_list[0]

    card_id = str(match.get("cardId") or "")
    profile = await async_call(session, auth, API_USER_PROFILE, {"cardId": card_id})
    balance = await async_call(session, auth, API_LAST_BALANCE, {"cardId": card_id})
    profile = profile if isinstance(profile, dict) else {}
    balance = balance if isinstance(balance, dict) else {}

    ladder = QinhuaGasCoordinator._parse_ladder_params(profile.get("params"))
    try:
        now_price = float(balance.get("nowPrice") or 0)
    except (TypeError, ValueError):
        now_price = 0.0

    return {
        "card_id": card_id,
        "user_name": str(profile.get("userName") or match.get("userName") or ""),
        "now_price": now_price,
        "ladder": ladder or {},
        "card_count": len(card_list),
    }


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Qinghua Gas."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            card_id = str(user_input.get("card_id") or "").strip()
            openid = str(user_input.get(CONF_OPENID) or "").strip()
            try:
                probed = await _probe(self.hass, card_id, openid)
            except QinhuaAuthError:
                errors["base"] = "invalid_auth"
            except ValueError:
                errors["base"] = "card_not_found"
            except QinhuaApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("秦华燃气配置探测失败")
                errors["base"] = "unknown"
            else:
                await self.async_set_unique_id(probed["card_id"])
                self._abort_if_unique_id_configured()

                self._basic_data = {
                    "card_id": probed["card_id"],
                    "user_name": probed["user_name"],
                    "now_price": str(probed["now_price"] or ""),
                    CONF_OPENID: openid,
                }
                self._ladder = {**DEFAULT_LADDER, **probed["ladder"]}
                return await self.async_step_billing_config()

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
        )

    async def async_step_billing_config(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Handle billing configuration step."""
        if user_input is not None:
            all_data = {**self._basic_data, **user_input}
            title = f"燃气卡 {all_data['card_id']} - {all_data.get('user_name') or '用户'}"
            return self.async_create_entry(title=title, data=all_data)

        ladder = getattr(self, "_ladder", DEFAULT_LADDER)
        return self.async_show_form(
            step_id="billing_config",
            data_schema=vol.Schema({
                vol.Optional(CONF_IS_PREPAID, default=False): bool,
                vol.Required(CONF_YEAR_LADDER_START, default="0101"): str,
                vol.Required(
                    CONF_LADDER_LEVEL_1, default=ladder[CONF_LADDER_LEVEL_1]
                ): vol.Coerce(float),
                vol.Required(
                    CONF_LADDER_LEVEL_2, default=ladder[CONF_LADDER_LEVEL_2]
                ): vol.Coerce(float),
                vol.Required(
                    CONF_LADDER_PRICE_1, default=ladder[CONF_LADDER_PRICE_1]
                ): vol.Coerce(float),
                vol.Required(
                    CONF_LADDER_PRICE_2, default=ladder[CONF_LADDER_PRICE_2]
                ): vol.Coerce(float),
                vol.Required(
                    CONF_LADDER_PRICE_3, default=ladder[CONF_LADDER_PRICE_3]
                ): vol.Coerce(float),
            }),
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle an options flow for Qinghua Gas.

    选项里改 openid / 卡号即可，不用删集成重建。
    阶梯参数只作兜底：接口 uwlj.params 能解析出来时以接口为准。
    """

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> FlowResult:
        """Manage the options."""
        errors: dict[str, str] = {}

        if user_input is not None:
            openid = str(user_input.get(CONF_OPENID) or "").strip()
            card_id = str(user_input.get("card_id") or "").strip()
            if not openid:
                errors["base"] = "invalid_auth"
            else:
                try:
                    probed = await _probe(self.hass, card_id, openid)
                except QinhuaAuthError:
                    errors["base"] = "invalid_auth"
                except ValueError:
                    errors["base"] = "card_not_found"
                except Exception:  # pylint: disable=broad-except
                    errors["base"] = "cannot_connect"
                else:
                    user_input["card_id"] = probed["card_id"]
                    if not user_input.get("user_name"):
                        user_input["user_name"] = probed["user_name"]
                    if not user_input.get("now_price"):
                        user_input["now_price"] = str(probed["now_price"] or "")
                    return self.async_create_entry(title="", data=user_input)

        data = self.config_entry.data
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_OPENID, default=data.get(CONF_OPENID, "")): str,
                    vol.Optional("card_id", default=data.get("card_id", "")): str,
                    vol.Optional("user_name", default=data.get("user_name", "")): str,
                    vol.Optional(
                        CONF_IS_PREPAID, default=data.get(CONF_IS_PREPAID, False)
                    ): bool,
                    vol.Required(
                        CONF_YEAR_LADDER_START,
                        default=data.get(CONF_YEAR_LADDER_START, "0101"),
                    ): str,
                    vol.Required(
                        CONF_LADDER_LEVEL_1,
                        default=data.get(CONF_LADDER_LEVEL_1, 480),
                    ): vol.Coerce(float),
                    vol.Required(
                        CONF_LADDER_LEVEL_2,
                        default=data.get(CONF_LADDER_LEVEL_2, 660),
                    ): vol.Coerce(float),
                    vol.Required(
                        CONF_LADDER_PRICE_1,
                        default=data.get(CONF_LADDER_PRICE_1, 2.18),
                    ): vol.Coerce(float),
                    vol.Required(
                        CONF_LADDER_PRICE_2,
                        default=data.get(CONF_LADDER_PRICE_2, 2.62),
                    ): vol.Coerce(float),
                    vol.Required(
                        CONF_LADDER_PRICE_3,
                        default=data.get(CONF_LADDER_PRICE_3, 3.27),
                    ): vol.Coerce(float),
                }
            ),
            errors=errors,
        )
