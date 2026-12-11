"""Constants for the Qinghua Gas integration."""
from homeassistant.const import Platform

DOMAIN = "qinhua_gas"

# 燃气阶梯配置
CONF_IS_PREPAID = "is_prepaid"
CONF_LADDER_LEVEL_1 = "ladder_level_1"
CONF_LADDER_LEVEL_2 = "ladder_level_2"
CONF_LADDER_PRICE_1 = "ladder_price_1"
CONF_LADDER_PRICE_2 = "ladder_price_2"
CONF_LADDER_PRICE_3 = "ladder_price_3"
CONF_YEAR_LADDER_START = "year_ladder_start"

# ---------------------------------------------------------------------------
# 认证方式
# ---------------------------------------------------------------------------
# 2026-12 起 wkf.qhgas.com 整体换成了统一登录网关，老的「请求体 tokenS 放会话串」
# 方式已彻底失效（任何 /rs/** 路径不带登录态都返回 {"code":401}）。
#
# 现网链路（已实测）：
#   1. POST /rs/auth {"openid": "...", "timestamp": <毫秒>}
#      -> {"code":200,"token":"...","session":{"publicKey":"MIIBIjANBg..."}}
#   2. 业务请求带 Authorization: Bearer <token> / Token: <openid> / Cookie
#      并带 ukey（RSA-OAEP-SHA256 封装的会话密钥）
#   3. 请求体 AES-256-GCM 加密：{"encrypted":"b64(iv):b64(ct||tag)"}
#
# 因为 openid 就能换 token（有效期 2h），集成每轮自动登录即可，无需人手抓 token。
CONF_OPENID = "openid"               # 微信用户标识，唯一的必填凭证

# 兼容旧版本配置项的键名（老实例里还留着，不再使用，但避免读取时报 KeyError）
CONF_AUTH_MODE = "auth_mode"
CONF_ACCESS_TOKEN = "access_token"
CONF_EXTRA_HEADERS = "extra_headers"

DEFAULT_AUTH_MODE = "openid"

# 接口地址（相对路径，客户端内部拼 HOST）
API_USER_CARD = "rs/WX/userCard"          # 用 openid 查绑定的卡号/户名
API_USER_PROFILE = "rs/WX/uwlj"           # 用户档案（含气价、阶梯 params、表型号）
API_LAST_BALANCE = "rs/WX/getLastBalance"  # 余额、当前气价、电池、阀门、信号
API_USAGE = "rs/WX/getFulseAnalysis"      # 日月用量（dateType=本月/上月，groupname=day）
