"""秦华燃气新版接口客户端：登录 + 国密封包（RSA-OAEP-SHA256 + AES-256-GCM）。

2026-12 起 wkf.qhgas.com 的 /rs/** 全部挂在统一登录网关后面，请求必须满足三件事：

1. `POST /rs/auth  {"openid": "...", "timestamp": <毫秒>}` 换登录态
   -> 返回 {token, session.publicKey}，并下发 Cookie Authorization=<token>
2. 每个业务请求带四个东西：
      Authorization: Bearer <token>
      Token: <openid>
      Cookie: Authorization=<token>
      ukey: <RSA 封装的会话密钥>
3. 请求体必须是 {"encrypted": "<b64(iv)>:<b64(ct||tag)>"}，明文是业务 JSON。

ukey 的明文（已验证可被服务端解开）：
    <aesKeyHex>|<毫秒时间戳>|<hex(iv16)>|<sha256hex(METHOD\nPATH\nUA\ntoken)>

响应若带 `x-enc-alg: GCM`，正文同样是 `b64(iv):b64(ct||tag)`，用同一个
aesKey 解密后才是 JSON。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import aiohttp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_LOGGER = logging.getLogger(__name__)

HOST = "http://wkf.qhgas.com"
AUTH_PATH = "rs/auth"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 NetType/WIFI "
    "MicroMessenger/7.0.20.1781(0x6700143B) WindowsWechat(0x63090a13) "
    "UnifiedPCWindowsWechat(0xf2542035) XWEB/26134 Flue"
)

# 明文白名单：这些路径不走封包（新前端同样的名单）
PLAIN_PATHS = ("logic/openapi", "auth/login", "getLogin", "file/getfile")

# 需要 tokenS 签名的路径前缀（新前端 $post 里的判断：rs/WX 与 rs/ywtb）
SIGN_PREFIXES = ("rs/WX", "rs/ywtb")
SIGN_SALT = "qhgas"


class QinhuaAuthError(Exception):
    """登录失败 / token 失效。"""


class QinhuaApiError(Exception):
    """业务异常（含服务端 500、返回 code != 200）。"""


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def _b64d(text: str) -> bytes:
    text = text.replace("-", "+").replace("_", "/").strip()
    return base64.b64decode(text + "=" * (-len(text) % 4))


def _normalize_path(path: str) -> str:
    """对齐前端 normalizeApiPath：确保以 / 开头、去掉尾部 /、去掉 /api 前缀。"""
    path = path or "/"
    if not path.startswith("/"):
        path = "/" + path
    if path.startswith("/api/"):
        path = path[4:]
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return path or "/"


@dataclass
class QinhuaSession:
    """一次登录得到的会话材料。"""

    openid: str
    token: str
    public_key_b64: str

    @property
    def auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Token": self.openid,
            "Cookie": f"Authorization={self.token}",
        }


def _seal_body(public_key_b64: str, data: dict | None, path: str, token: str) -> dict[str, Any]:
    """按新前端的算法封包，返回 {ukey, encrypted, aes_key}。"""
    aes_key = os.urandom(32)
    iv = os.urandom(16)

    digest_src = "POST\n" + _normalize_path(path) + "\n" + USER_AGENT + "\n" + token
    digest = hashlib.sha256(digest_src.encode()).hexdigest()
    ukey_plain = f"{aes_key.hex()}|{int(time.time() * 1000)}|{iv.hex()}|{digest}"

    pub = serialization.load_der_public_key(_b64d(public_key_b64))
    ukey = _b64e(
        pub.encrypt(
            ukey_plain.encode(),
            padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
        )
    )

    encrypted = None
    if data is not None:
        plain = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        iv2 = os.urandom(12)
        ct = AESGCM(aes_key).encrypt(iv2, plain, None)
        encrypted = f"{_b64e(iv2)}:{_b64e(ct)}"

    return {"ukey": ukey, "encrypted": encrypted, "aes_key": aes_key}


def _open_response(text: str, aes_key: bytes, enc_alg: str | None) -> Any:
    """解密响应。带 x-enc-alg=GCM 时正文是裸 iv:ct 或 {"encrypted": "iv:ct"}。"""
    body = (text or "").strip()
    if not body:
        return None

    payload = body
    if body.startswith("{"):
        try:
            obj = json.loads(body)
        except ValueError:
            return body
        if not (isinstance(obj, dict) and isinstance(obj.get("encrypted"), str)):
            return obj
        payload = obj["encrypted"]

    if ":" not in payload:
        return payload

    iv_b64, ct_b64 = payload.split(":", 1)
    try:
        plain = AESGCM(aes_key).decrypt(_b64d(iv_b64), _b64d(ct_b64), None)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("响应解密失败(alg=%s): %s", enc_alg, err)
        return body
    try:
        return json.loads(plain.decode())
    except ValueError:
        return plain.decode("utf-8", "replace")


async def async_login(session: aiohttp.ClientSession, openid: str) -> QinhuaSession:
    """用 openid 换登录态（token + RSA 公钥）。"""
    body = {"openid": openid, "timestamp": int(time.time() * 1000)}
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": HOST,
    }
    async with session.post(
        f"{HOST}/{AUTH_PATH}", data=json.dumps(body), headers=headers, timeout=aiohttp.ClientTimeout(total=20)
    ) as resp:
        text = await resp.text()
        if resp.status != 200:
            raise QinhuaAuthError(f"登录失败 HTTP {resp.status}: {text[:200]}")
        try:
            data = json.loads(text)
        except ValueError as err:
            raise QinhuaAuthError(f"登录返回非 JSON: {text[:200]}") from err

    if not isinstance(data, dict) or not data.get("token"):
        raise QinhuaAuthError(f"登录失败: {str(data)[:200]}")

    public_key = (data.get("session") or {}).get("publicKey")
    if not public_key:
        raise QinhuaAuthError("登录返回缺少 session.publicKey")

    return QinhuaSession(
        openid=data.get("openid") or openid,
        token=data["token"],
        public_key_b64=public_key,
    )


async def async_call(
    session: aiohttp.ClientSession,
    auth: QinhuaSession,
    path: str,
    data: dict | None = None,
) -> Any:
    """发一个已封包的业务请求，返回解密后的 JSON。

    请求体结构与前端 $post 一致：{"data": <业务参数>, "tokenS": md5(json+"qhgas")}
    tokenS 只对 rs/WX、rs/ywtb 前缀计算，且是对「不含 tokenS 的完整信封」做 MD5。
    """
    clean = path.lstrip("/")
    body_obj: dict[str, Any] = {"data": data if data is not None else {}}
    if any(clean.startswith(p) for p in SIGN_PREFIXES):
        body_obj["tokenS"] = hashlib.md5(
            (
                json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")) + SIGN_SALT
            ).encode()
        ).hexdigest()

    sealed = _seal_body(auth.public_key_b64, body_obj, clean, auth.token)

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": HOST,
        "Referer": f"{HOST}/index.html?title=%E7%87%83%E6%B0%94%E4%B8%9A%E5%8A%A1&openid={auth.openid}",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "ukey": sealed["ukey"],
        **auth.auth_headers,
    }
    body = {"encrypted": sealed["encrypted"]} if sealed["encrypted"] else {}

    async with session.post(
        f"{HOST}/{clean}",
        data=json.dumps(body, separators=(",", ":")),
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=20),
    ) as resp:
        text = await resp.text()
        enc_alg = resp.headers.get("x-enc-alg")
        status = resp.status

    result = _open_response(text, sealed["aes_key"], enc_alg)

    if status == 401:
        raise QinhuaAuthError(f"401: {result or text[:120]}")
    if isinstance(result, dict):
        code = result.get("code")
        if code in (401, 403):
            raise QinhuaAuthError(result.get("msg") or f"code={code}")
        if code not in (None, 0, 200):
            raise QinhuaApiError(f"code={code} msg={result.get('msg')}")
        if code in (0, 200) and "data" in result:
            return result.get("data")
    if status >= 500:
        raise QinhuaApiError(f"HTTP {status}: {str(result)[:200]}")
    return result
