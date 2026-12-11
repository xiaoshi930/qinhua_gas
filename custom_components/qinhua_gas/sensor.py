"""Sensor platform for Qinghua Gas integration."""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    API_LAST_BALANCE,
    API_USAGE,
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
from .statistics import (
    async_import_gas_cost_statistics,
    async_import_gas_statistics,
)
from .storage import QinhuaGasStorage

_LOGGER = logging.getLogger(__name__)

# 燃气阶梯默认值
DEFAULT_LADDER_LEVEL_1 = 480
DEFAULT_LADDER_LEVEL_2 = 660
DEFAULT_LADDER_PRICE_1 = 2.18
DEFAULT_LADDER_PRICE_2 = 2.62
DEFAULT_LADDER_PRICE_3 = 3.27
DEFAULT_YEAR_LADDER_START = "0101"

# 统一登录网关返回 401 时的提示语（用于实体属性 / 日志）
AUTH_ERROR_HINT = "登录态失效：本集成用 openid 自动登录，请检查「配置 → 选项」里的 openid 是否有效"

# 客户端异常直接复用 qhgas_api 里的定义，避免两套异常互相不认识
QinhuaGasAuthError = QinhuaAuthError


def _to_float(value: Any, default: float = 0.0) -> float:
    """把接口里的字符串数字安全转成 float（"null" / "" / None 都回落默认值）。"""
    try:
        if value is None or value == "" or value == "null":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _trim_ms(value: Any) -> str:
    """去掉时间戳末尾的 .0（如 2026-12-11 20:10:00.0 -> 2026-12-11 20:10:00）。"""
    text = str(value or "").strip()
    if text.endswith(".0"):
        text = text[:-2]
    return text


def _format_address(profile: dict) -> str:
    """拼出人可读的用气地址：小区/路 + 栋 + 单元 + 层 + 房。"""
    unit = str(profile.get("unitName") or "").split("  ")[0].strip()
    road = str(profile.get("road") or "").strip()
    parts = [
        unit or road,
        str(profile.get("cusDom") or "").strip(),
        str(profile.get("cusDy") or "").strip(),
        str(profile.get("cusFloor") or "").strip(),
        str(profile.get("cusRoom") or "").strip(),
    ]
    base = parts[0]
    tail = "".join(
        f"{value}{suffix}"
        for value, suffix in zip(parts[1:], ("栋", "单元", "层", "室"))
        if value and value != "null"
    )
    if base and tail:
        return f"{base}{tail}"
    return base or tail or road


def build_device_info(card_id: str) -> DeviceInfo:
    """构造同卡号下多个实体共用的设备信息。

    同一卡号的实体必须使用**同一组 identifiers**，否则 HA 会为每个实体各建一个设备。
    """
    return DeviceInfo(
        identifiers={(DOMAIN, card_id)},
        name=f"秦华燃气 {card_id}",
        manufacturer="秦华燃气",
        model="燃气表",
    )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Qinghua Gas sensor platform."""
    config = entry.data

    # coordinator 在 __init__.py 中创建并完成首次刷新，这里直接复用
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = [
        QinhuaGasSensor(coordinator, config),
        QinhuaGasTotalGasSensor(coordinator, config),
        QinhuaGasTotalCostSensor(coordinator, config),
    ]

    hass.data[DOMAIN][entry.entry_id]["entities"] = entities

    async_add_entities(entities, True)


class QinhuaGasCoordinator(DataUpdateCoordinator):
    """Coordinator for Qinghua Gas data."""

    def __init__(self, hass: HomeAssistant, config: dict):
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=2),
        )
        self.config = config
        self.last_update_time = datetime.now()
        # 最近一次认证失败的原因；成功后清空。只在属性里展示，不影响取值。
        self.auth_error: str | None = None
        self.last_error: str | None = None

        # 初始化持久化存储
        card_id = config.get("card_id", "default")
        self._storage = QinhuaGasStorage(hass, card_id)
        self.data = None
        # 当前生效的年阶梯参数：接口 params 解析成功就覆盖配置值
        self._ladder = self._config_ladder()

    async def async_load_storage(self) -> None:
        """Load persistent storage data asynchronously."""
        await self._storage.async_load()
        if self._storage.data.get("dayList"):
            self.data = dict(self._storage.data)

    async def _async_update_data(self):
        """抓取燃气数据。

        2026-12 起秦华换成了统一登录网关，链路是：
            POST /rs/auth {openid, timestamp}   -> token + RSA 公钥
            每个业务请求：Bearer/Token/Cookie 三件套 + ukey 封包 + 请求体 AES-GCM
        这里不再需要人手抓 token：只要 openid 就能每轮自动登录，token 过期也无所谓。
        """
        openid = str(self.config.get(CONF_OPENID) or "").strip()
        card_id = str(self.config.get("card_id") or "").strip()
        if not openid:
            # 老实例升级上来时没有 openid：历史曲线照画，属性里标明原因，
            # 用户去「配置 → 选项」补一个 openid 就恢复。
            self.auth_error = "未配置 openid（请到「配置 → 选项」填写 openid）"
            _LOGGER.error("秦华燃气未配置 openid，无法自动登录")
            if self._storage.data.get("dayList"):
                self.data = dict(self._storage.data)
                await self._import_statistics(card_id)
                return self.data
            raise UpdateFailed("未配置 openid")

        session = async_get_clientsession(self.hass)
        try:
            auth = await async_login(session, openid)

            # 没填卡号时用 openid 反查绑定的卡（多卡用户请显式填卡号）
            if not card_id:
                cards = await async_call(session, auth, API_USER_CARD, {"userId": openid})
                if isinstance(cards, list) and cards:
                    card_id = str(cards[0].get("cardId") or "").strip()
                if not card_id:
                    raise QinhuaGasAuthError("该 openid 下没有绑定的燃气卡号，请在选项里填写卡号")
                self.config["card_id"] = card_id

            profile = await async_call(session, auth, API_USER_PROFILE, {"cardId": card_id})
            balance_info = await async_call(session, auth, API_LAST_BALANCE, {"cardId": card_id})
            usage_now = await async_call(
                session, auth, API_USAGE,
                {"f_card_id": card_id, "dateType": "本月", "groupname": "day"},
            )
            usage_prev = await async_call(
                session, auth, API_USAGE,
                {"f_card_id": card_id, "dateType": "上月", "groupname": "day"},
            )

            profile = profile if isinstance(profile, dict) else {}
            balance_info = balance_info if isinstance(balance_info, dict) else {}

            # 气价 / 阶梯参数接口自带，优先用接口的，配置项只作兜底
            self._ladder = self._parse_ladder_params(profile.get("params")) or self._config_ladder()

            new_days = self._convert_day_list(usage_now) + self._convert_day_list(usage_prev)

            scalars = {
                "date": _trim_ms(balance_info.get("date")),
                "balance": _to_float(balance_info.get("balance")),
                "consumer_name": profile.get("userName") or self.config.get("user_name", ""),
                "now_price": _to_float(balance_info.get("nowPrice"))
                or _to_float(profile.get("userlevelId")),
                "battery_level": _to_float(balance_info.get("battery_level")),
                "valve_state": balance_info.get("valveState") or "",
                "signal": _to_float(balance_info.get("signal")),
                "meter_type": profile.get("meter_types_name") or "",
                "address": _format_address(profile),
                "pay_type": profile.get("payType") or "",
                "user_nature": profile.get("user_nature") or "",
                "unit_name": profile.get("unitName") or "",
                "ladder": self._ladder,
            }

            # 合并 + 在全量历史上重算费用 + 落盘，一次 executor 搞定
            merged = await self.hass.async_add_executor_job(
                self._merge_and_recalc, new_days, scalars
            )
            self.data = merged
            self.last_update_time = datetime.now()
            self.auth_error = None
            self.last_error = None

            # 回填 HA 长期统计，供能源面板「燃气消耗 / 成本跟踪」显示历史曲线
            await self._import_statistics(card_id)

            return self.data

        except QinhuaGasAuthError as ex:
            # 认证失效：不要把实体打成 unavailable，本地 dayList 照样能画历史曲线，
            # 只在属性里挂一条「认证状态」，配合日志提醒用户。
            self.auth_error = str(ex)
            self.last_error = str(ex)
            _LOGGER.error("秦华燃气认证失败: %s", ex)
            if self._storage.data.get("dayList"):
                self.data = dict(self._storage.data)
                await self._import_statistics(self.config.get("card_id", ""))
                return self.data
            raise UpdateFailed(str(ex)) from ex

        except QinhuaApiError as ex:
            self.last_error = str(ex)
            _LOGGER.error("秦华燃气接口报错: %s", ex)
            if self._storage.data.get("dayList"):
                self.data = dict(self._storage.data)
                await self._import_statistics(self.config.get("card_id", ""))
                return self.data
            raise UpdateFailed(str(ex)) from ex

        except Exception as ex:  # pylint: disable=broad-except
            self.last_error = str(ex)
            _LOGGER.error("更新燃气数据失败: %s", ex)
            if self._storage.data.get("dayList"):
                self.data = dict(self._storage.data)
                await self._import_statistics(self.config.get("card_id", ""))
                return self.data
            raise UpdateFailed(f"Error updating gas data: {ex}") from ex

    def _merge_and_recalc(self, new_days: list, scalars: dict) -> dict:
        """把新日数据并入历史 → 在全量历史上重算日/月/年 → 落盘（同步，跑在 executor）。

        关键点：日费用必须基于**合并后的全量历史**重算，否则年阶梯累计只算到
        最近两个月，阶梯档位永远判错。storage 只增不删，所以重算不会丢历史。
        """
        existing = {
            item["day"]: item
            for item in self._storage.data.get("dayList", [])
            if isinstance(item, dict) and item.get("day")
        }
        for item in new_days:
            if item.get("day"):
                existing[item["day"]] = item

        days_asc = sorted(existing.values(), key=lambda x: x["day"])
        days_asc = self._calculate_daily_cost(days_asc)
        month_list = self._process_month_data(days_asc)

        payload = dict(scalars)
        payload["dayList"] = days_asc
        payload["monthList"] = month_list
        return self._storage.update(payload)

    def _config_ladder(self) -> dict[str, float]:
        """配置项里的阶梯参数（接口解析失败时兜底）。"""
        return {
            "ladder_level_1": self.config.get(CONF_LADDER_LEVEL_1, DEFAULT_LADDER_LEVEL_1),
            "ladder_level_2": self.config.get(CONF_LADDER_LEVEL_2, DEFAULT_LADDER_LEVEL_2),
            "ladder_price_1": self.config.get(CONF_LADDER_PRICE_1, DEFAULT_LADDER_PRICE_1),
            "ladder_price_2": self.config.get(CONF_LADDER_PRICE_2, DEFAULT_LADDER_PRICE_2),
            "ladder_price_3": self.config.get(CONF_LADDER_PRICE_3, DEFAULT_LADDER_PRICE_3),
        }

    @staticmethod
    def _parse_ladder_params(params: Any) -> dict[str, float] | None:
        """从 uwlj 返回的 params 竖线串里解析年阶梯气价。

        实测串形如 `...|2.14|480|2.57|660|3.21|...`，即「价1|档1|价2|档2|价3」。
        串里还混着壁挂炉等其它价目表，取第一个满足 价1<价2<价3 且 档1<档2 的
        五元组，正好是民用阶梯。解析不出来就返回 None，交给配置兜底。
        """
        if not isinstance(params, str) or "|" not in params:
            return None
        tokens = params.split("|")
        for i in range(len(tokens) - 4):
            try:
                nums = [float(x) for x in tokens[i:i + 5]]
            except (TypeError, ValueError):
                continue
            p1, l1, p2, l2, p3 = nums
            if p1 < p2 < p3 and 0 < l1 < l2 and l1.is_integer() and l2.is_integer():
                return {
                    "ladder_level_1": l1,
                    "ladder_level_2": l2,
                    "ladder_price_1": p1,
                    "ladder_price_2": p2,
                    "ladder_price_3": p3,
                }
        return None

    async def _import_statistics(self, card_id: str) -> None:
        """把历史日用气量 / 日燃气费回填到 HA 长期统计（能源面板依赖它）。

        单独抽成一个方法是为了让回填与**接口是否可用解耦**：只要 storage 里
        有 dayList 就尝试回填，避免接口抽风时能源面板一直没有历史。
        两份统计互不影响，各自失败只记 warning，不影响实体数据。
        """
        # 回填 HA 长期统计，供能源面板「燃气消耗」显示历史曲线
        try:
            await async_import_gas_statistics(self.hass, self._storage, card_id)
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.warning("导入燃气长期统计失败: %s", ex)

        # 回填「燃气费」统计，供能源面板「成本跟踪 → 统计」显示历史成本曲线
        try:
            await async_import_gas_cost_statistics(self.hass, self._storage, card_id)
        except Exception as ex:  # pylint: disable=broad-except
            _LOGGER.warning("导入燃气费长期统计失败: %s", ex)

    # 请求构造 / 响应解析全部搬到 qhgas_api.py（登录 + ukey 封包 + 响应解密）
    # 业务数据由 qhgas_api 直接返回 JSON，这里只做结构归一
    def _convert_day_list(self, raw_data: list) -> list:
        """Convert raw daily data to standard format.

        Handles various possible field names from the API.
        """
        result = []
        for item in raw_data:
            if not isinstance(item, dict):
                continue

            # 尝试多种日期字段名
            day = (
                item.get("f_date")
                or item.get("f_hand_date")
                or item.get("date")
                or item.get("day")
                or ""
            )
            if not day:
                continue

            # 格式化日期为 YYYY-MM-DD
            day = self._normalize_date(day)
            if not day:
                continue

            # 尝试多种用气量字段名
            day_ele_num = float(
                item.get("f_gas")
                or item.get("f_oughtamount")
                or item.get("f_consumption")
                or item.get("dayEleNum")
                or item.get("gas")
                or 0
            )

            result.append({
                "day": day,
                "dayEleNum": day_ele_num,
                "dayEleCost": 0,
            })

        return result

    def _normalize_date(self, date_str: str) -> str:
        """Normalize date string to YYYY-MM-DD format."""
        if not date_str:
            return ""
        date_str = str(date_str).strip()
        # 已经是标准格式
        if len(date_str) == 10 and date_str[4] == "-" and date_str[7] == "-":
            return date_str
        # YYYYMMDD 格式
        if len(date_str) == 8 and date_str.isdigit():
            return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
        # 尝试其他格式
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d", "%Y.%m.%d"):
            try:
                dt = datetime.strptime(date_str, fmt)
                return dt.strftime("%Y-%m-%d")
            except ValueError:
                continue
        return ""

    def _calculate_daily_cost(self, day_list: list) -> list:
        """Calculate daily gas cost based on year-ladder billing.

        阶梯参数优先取接口（uwlj.params 解析出来的），解析失败才用配置值——
        这样气价调整后用户不用再去改集成选项。
        """
        ladder = self._ladder or self._config_ladder()
        ladder_level_1 = ladder["ladder_level_1"]
        ladder_level_2 = ladder["ladder_level_2"]
        price_1 = ladder["ladder_price_1"]
        price_2 = ladder["ladder_price_2"]
        price_3 = ladder["ladder_price_3"]
        year_ladder_start = self.config.get(CONF_YEAR_LADDER_START, DEFAULT_YEAR_LADDER_START)

        for item in day_list:
            day_ele_num = item["dayEleNum"]
            current_day = item["day"]

            # 计算年阶梯
            current_year = int(current_day.split("-")[0])
            current_month = int(current_day.split("-")[1])
            current_day_int = int(current_day.split("-")[2])

            start_month = int(year_ladder_start[:2])
            start_day_int = int(year_ladder_start[2:])

            if (current_month < start_month) or (current_month == start_month and current_day_int < start_day_int):
                ladder_year = current_year - 1
            else:
                ladder_year = current_year

            year_ladder_start_date = f"{ladder_year}-{year_ladder_start[:2]}-{year_ladder_start[2:]}"

            # 计算年累计用气量
            year_accumulated = 0
            for data in day_list:
                if data["day"] >= year_ladder_start_date and data["day"] <= current_day:
                    year_accumulated += data["dayEleNum"]

            # 根据阶梯计算费用
            day_cost = self._calculate_ladder_cost(
                day_ele_num, year_accumulated,
                ladder_level_1, ladder_level_2,
                price_1, price_2, price_3,
            )
            item["dayEleCost"] = round(day_cost, 2)

        return day_list

    def _calculate_ladder_cost(
        self, day_ele_num, year_accumulated,
        ladder_level_1, ladder_level_2,
        price_1, price_2, price_3,
    ):
        """Calculate cost based on year-ladder billing."""
        if day_ele_num == 0:
            return 0

        if year_accumulated <= ladder_level_1:
            return day_ele_num * price_1
        elif year_accumulated <= ladder_level_2:
            if year_accumulated - day_ele_num <= ladder_level_1:
                first_part = ladder_level_1 - (year_accumulated - day_ele_num)
                second_part = day_ele_num - first_part
                return first_part * price_1 + second_part * price_2
            else:
                return day_ele_num * price_2
        else:
            if year_accumulated - day_ele_num <= ladder_level_1:
                first_part = ladder_level_1 - (year_accumulated - day_ele_num)
                remaining = day_ele_num - first_part
                if year_accumulated - day_ele_num + first_part + remaining <= ladder_level_2:
                    second_part = ladder_level_2 - (year_accumulated - day_ele_num + first_part)
                    third_part = remaining - second_part
                    return first_part * price_1 + second_part * price_2 + third_part * price_3
                else:
                    return day_ele_num * price_3
            elif year_accumulated - day_ele_num <= ladder_level_2:
                second_part = ladder_level_2 - (year_accumulated - day_ele_num)
                third_part = day_ele_num - second_part
                return second_part * price_2 + third_part * price_3
            else:
                return day_ele_num * price_3

    def _process_month_data(self, day_list: list) -> list:
        """Process monthly data from daily data."""
        try:
            month_map = {}
            for day_item in day_list:
                month_str = day_item["day"][:7]  # YYYY-MM
                if month_str not in month_map:
                    month_map[month_str] = {
                        "month": month_str,
                        "monthEleNum": 0,
                        "monthEleCost": 0,
                    }
                month_map[month_str]["monthEleNum"] += day_item.get("dayEleNum", 0)
                month_map[month_str]["monthEleCost"] += day_item.get("dayEleCost", 0)

            result = []
            for month_data in month_map.values():
                result.append({
                    "month": month_data["month"],
                    "monthEleNum": round(month_data["monthEleNum"], 2),
                    "monthEleCost": round(month_data["monthEleCost"], 2),
                })

            return sorted(result, key=lambda x: x["month"], reverse=True)
        except Exception as ex:
            _LOGGER.error("处理月数据失败: %s", ex)
            return []

    def _process_year_data(self, month_list: list) -> list:
        """Process yearly data from monthly data."""
        try:
            year_map = {}
            for month_data in month_list:
                year = month_data["month"].split("-")[0]
                if year not in year_map:
                    year_map[year] = {
                        "year": year,
                        "yearEleNum": 0,
                        "yearEleCost": 0,
                    }
                year_map[year]["yearEleNum"] += month_data.get("monthEleNum", 0)
                year_map[year]["yearEleCost"] += month_data.get("monthEleCost", 0)

            result = []
            for year_data in year_map.values():
                result.append({
                    "year": year_data["year"],
                    "yearEleNum": round(year_data["yearEleNum"], 2),
                    "yearEleCost": round(year_data["yearEleCost"], 2),
                })

            return sorted(result, key=lambda x: x["year"], reverse=True)
        except Exception as ex:
            _LOGGER.error("处理年数据失败: %s", ex)
            return []


class QinhuaGasSensor(SensorEntity):
    """Representation of a Qinghua Gas sensor."""

    def __init__(self, coordinator: QinhuaGasCoordinator, config: dict):
        """Initialize the sensor."""
        self.coordinator = coordinator
        self.config = config
        card_id = config.get("card_id", "")
        self._attr_unique_id = f"qinhua_gas_{card_id}"
        self._attr_name = f"秦华燃气 {card_id}"
        self._attr_icon = "mdi:fire"
        self._attr_native_unit_of_measurement = "元"
        self._card_id = card_id
        self._attr_device_info = build_device_info(card_id)

    @property
    def available(self):
        """Return if entity is available."""
        return self.coordinator.data is not None and bool(self.coordinator.data.get("dayList"))

    @property
    def native_value(self):
        """Return the state of the sensor."""
        if self.coordinator.data:
            return self.coordinator.data.get("balance", 0)
        return 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes."""
        attrs = {}

        if self.coordinator.data:
            day_list = self.coordinator.data.get("dayList", [])
            if day_list:
                sorted_days = sorted(day_list, key=lambda x: x["day"], reverse=True)
                recent_days = sorted_days[:7]

                if recent_days:
                    daily_costs = [day.get("dayEleCost", 0) for day in recent_days]
                    avg_daily_cost = sum(daily_costs) / len(daily_costs)

                    balance = self.coordinator.data.get("balance", 0)
                    if avg_daily_cost > 0:
                        estimated_days = balance / avg_daily_cost
                        try:
                            latest_day = sorted_days[0]["day"]
                            latest_date = datetime.strptime(latest_day, "%Y-%m-%d")
                            today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                            days_since_latest = (today - latest_date).days
                            remaining_days = max(0, estimated_days - days_since_latest)

                            attrs["日均消费"] = round(avg_daily_cost, 2)
                            attrs["剩余天数"] = math.ceil(remaining_days)
                            attrs["预付费"] = "是" if self.config.get(CONF_IS_PREPAID, False) else "否"
                        except (ValueError, IndexError) as e:
                            _LOGGER.error("计算剩余天数时出错: %s", e)

            attrs.update({
                "date": self.coordinator.data.get("date", ""),
                "daylist": self.coordinator.data.get("dayList", []),
                "monthlist": self.coordinator.data.get("monthList", []),
                "yearlist": self.coordinator.data.get("yearList", []),
                # 表况：物联网表才有这几项，普通卡表为空
                "表型号": self.coordinator.data.get("meter_type", ""),
                "当前气价": self.coordinator.data.get("now_price", 0),
                "电池电量": self.coordinator.data.get("battery_level", 0),
                "阀门状态": self.coordinator.data.get("valve_state", ""),
                "信号强度": self.coordinator.data.get("signal", 0),
                "缴费方式": self.coordinator.data.get("pay_type", ""),
                "用气性质": self.coordinator.data.get("user_nature", ""),
                "用气地址": self.coordinator.data.get("address", ""),
                "户名": self.coordinator.data.get("consumer_name", ""),
            })

        # 计费标准信息（阶梯参数优先用接口 params 解析出来的）
        ladder = self.coordinator._ladder or self.coordinator._config_ladder()
        ladder_level_1 = ladder["ladder_level_1"]
        ladder_level_2 = ladder["ladder_level_2"]
        price_1 = ladder["ladder_price_1"]
        price_2 = ladder["ladder_price_2"]
        price_3 = ladder["ladder_price_3"]
        year_ladder_start = self.config.get(CONF_YEAR_LADDER_START, DEFAULT_YEAR_LADDER_START)

        billing_attrs = {"计费标准": "年阶梯"}

        # 获取当前阶梯档和累计用气量
        ladder_info = self._get_ladder_info()
        billing_attrs.update(ladder_info)

        billing_attrs["年阶梯第2档起始气量"] = ladder_level_1
        billing_attrs["年阶梯第3档起始气量"] = ladder_level_2
        billing_attrs["年阶梯第1档气价"] = price_1
        billing_attrs["年阶梯第2档气价"] = price_2
        billing_attrs["年阶梯第3档气价"] = price_3

        # 当前年阶梯日期范围
        current_date = datetime.now()
        current_year = current_date.year
        current_month = current_date.month
        current_day_int = current_date.day
        start_month = int(year_ladder_start[:2])
        start_day = int(year_ladder_start[2:])

        if (current_month < start_month) or (current_month == start_month and current_day_int < start_day):
            ladder_year = current_year - 1
        else:
            ladder_year = current_year

        year_ladder_start_date_formatted = f"{ladder_year}.{year_ladder_start[:2]}.{year_ladder_start[2:]}"
        start_date_next_year = datetime(ladder_year + 1, start_month, start_day)
        end_date = start_date_next_year - timedelta(days=1)
        year_ladder_end_date_formatted = f"{end_date.year}.{end_date.month:02d}.{end_date.day:02d}"

        billing_attrs["当前年阶梯起始日期"] = year_ladder_start_date_formatted
        billing_attrs["当前年阶梯结束日期"] = year_ladder_end_date_formatted

        attrs["计费标准"] = billing_attrs

        attrs["数据源"] = "秦华燃气"
        attrs["最后同步日期"] = self.coordinator.last_update_time.strftime("%Y-%m-%d %H:%M:%S")
        attrs["认证方式"] = "openid 自动登录（Bearer + ukey 封包）"
        attrs["认证状态"] = self.coordinator.auth_error or "正常"

        return attrs

    def _get_ladder_info(self):
        """获取当前阶梯档和累计用气量信息."""
        try:
            if not self.coordinator.data or not self.coordinator.data.get("dayList"):
                return {}

            day_list = self.coordinator.data.get("dayList", [])
            if not day_list:
                return {}

            sorted_days = sorted(day_list, key=lambda x: x["day"], reverse=True)
            latest_day_data = sorted_days[0]

            ladder = self.coordinator._ladder or self.coordinator._config_ladder()
            ladder_level_1 = ladder["ladder_level_1"]
            ladder_level_2 = ladder["ladder_level_2"]
            year_ladder_start = self.config.get(CONF_YEAR_LADDER_START, DEFAULT_YEAR_LADDER_START)

            current_day = latest_day_data["day"]
            current_year = int(current_day.split("-")[0])
            current_month = int(current_day.split("-")[1])
            current_day_int = int(current_day.split("-")[2])

            start_month = int(year_ladder_start[:2])
            start_day_int = int(year_ladder_start[2:])

            if (current_month < start_month) or (current_month == start_month and current_day_int < start_day_int):
                ladder_year = current_year - 1
            else:
                ladder_year = current_year

            year_ladder_start_date = f"{ladder_year}-{year_ladder_start[:2]}-{year_ladder_start[2:]}"

            year_accumulated = 0
            for data in day_list:
                if data["day"] >= year_ladder_start_date and data["day"] <= current_day:
                    year_accumulated += data["dayEleNum"]

            if year_accumulated <= ladder_level_1:
                current_ladder = "第1档"
            elif year_accumulated <= ladder_level_2:
                current_ladder = "第2档"
            else:
                current_ladder = "第3档"

            return {
                "当前年阶梯档": current_ladder,
                "年阶梯累计用气量": round(year_accumulated, 2),
            }
        except Exception as ex:
            _LOGGER.error("获取阶梯信息失败: %s", ex)
            return {}

    async def async_added_to_hass(self):
        """When entity is added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self.async_write_ha_state))


class QinhuaGasTotalGasSensor(SensorEntity):
    """累计用气量传感器，供 HA 能源面板的「燃气消耗」使用。

    取值 = 全部日用气量之和（storage 的 dayList 只增不删、不重算历史日，故单调不减）。

    刻意**不设置** state_class：statistics.py 已把同一份日用量回填为外部长期统计
    （statistic_id `qinhua_gas:total_gas_<card_id>`，含完整历史）。若本实体再带
    state_class，Recorder 会为它额外生成一份同源统计，两条会并列出现在能源面板的
    数据源下拉里、且显示名相同，极易被同时选中，导致用气量被算两遍。
    """

    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: QinhuaGasCoordinator, config: dict):
        """Initialize the sensor."""
        self.coordinator = coordinator
        self.config = config
        card_id = config.get("card_id", "")
        self._card_id = card_id
        self._attr_unique_id = f"qinhua_gas_{card_id}_total_gas"
        self._attr_name = f"秦华燃气 {card_id} 累计用气"
        self._attr_icon = "mdi:fire"
        self._attr_device_info = build_device_info(card_id)
        if card_id:
            self.entity_id = f"sensor.qinhua_gas_{card_id}_total_gas"

    @property
    def available(self):
        """Return if entity is available."""
        return self.coordinator.data is not None and bool(
            self.coordinator.data.get("dayList")
        )

    @property
    def native_value(self):
        """Return lifetime cumulative gas usage in m³."""
        if not self.coordinator.data:
            return 0
        return round(
            sum(
                float(day.get("dayEleNum", 0) or 0)
                for day in self.coordinator.data.get("dayList", [])
            ),
            2,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return state attributes."""
        data = self.coordinator.data or {}
        current_year = str(datetime.now().year)
        current_year_num = next(
            (
                item.get("yearEleNum", 0)
                for item in data.get("yearList", [])
                if item.get("year") == current_year
            ),
            0,
        )
        return {
            "当年用气": round(float(current_year_num or 0), 2),
            "数据源": "秦华燃气",
            "最后同步日期": self.coordinator.last_update_time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def async_added_to_hass(self):
        """When entity is added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self.async_write_ha_state))


class QinhuaGasTotalCostSensor(SensorEntity):
    """累计燃气费传感器，供 HA 能源面板的成本跟踪使用。

    取值 = 全部日费用（dayEleCost）之和。

    属性选择说明：
    - `device_class = MONETARY` + `state_class = TOTAL`：HA 的
      `DEVICE_CLASS_STATE_CLASSES[MONETARY]` 只允许 `total`。Recorder 会为它生成
      长期统计，于是它可以直接出现在「能源」面板 → 燃气 → 成本跟踪的
      「使用跟踪总成本的实体」（stat_cost）下拉里。
    - 必须是 `total` 而不是 `total_increasing`：阶梯气价参数可改、日费用会整段重算，
      累计值允许下降；`total_increasing` 遇到下降会被 recorder 当成换表重置，
      把整个数值记成一笔新消费。
    - 这条统计是**实体统计**（statistic_id 就是 `sensor.xxx`），与累计用气的外部
      统计（`qinhua_gas:total_gas_xxx`）互不相干，不会重复计量。
    """

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = "元"
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: QinhuaGasCoordinator, config: dict):
        """Initialize the sensor."""
        self.coordinator = coordinator
        self.config = config
        card_id = config.get("card_id", "")
        self._card_id = card_id
        self._attr_unique_id = f"qinhua_gas_{card_id}_total_cost"
        self._attr_name = f"秦华燃气 {card_id} 累计燃气费"
        self._attr_icon = "mdi:cash-multiple"
        self._attr_device_info = build_device_info(card_id)
        if card_id:
            self.entity_id = f"sensor.qinhua_gas_{card_id}_total_cost"

    @property
    def available(self):
        """Return if entity is available."""
        return self.coordinator.data is not None and bool(
            self.coordinator.data.get("dayList")
        )

    @property
    def native_value(self):
        """Return lifetime cumulative gas cost in CNY."""
        if not self.coordinator.data:
            return 0
        return round(
            sum(
                float(day.get("dayEleCost", 0) or 0)
                for day in self.coordinator.data.get("dayList", [])
            ),
            2,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return state attributes."""
        data = self.coordinator.data or {}
        current_year = str(datetime.now().year)
        current_year_cost = next(
            (
                item.get("yearEleCost", 0)
                for item in data.get("yearList", [])
                if item.get("year") == current_year
            ),
            0,
        )
        return {
            "当年燃气费": round(float(current_year_cost or 0), 2),
            "累计用气": round(
                sum(
                    float(day.get("dayEleNum", 0) or 0)
                    for day in data.get("dayList", [])
                ),
                2,
            ),
            "数据源": "秦华燃气",
            "最后同步日期": self.coordinator.last_update_time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def async_added_to_hass(self):
        """When entity is added to hass."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self.async_write_ha_state))
