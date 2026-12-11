"""Minimal Xiaomi MIoT cloud client compatible with UnderglowLite.

Protocol reproduced from the APK (dev.underglow.lite v2.6.0):
  * login  : account.xiaomi.com Passport QR flow (long polling)
  * api    : https://api.io.mi.com/app/miotspec/prop/{get,set}
  * crypto : RC4 (KSA + 1024-byte drop) + SHA1 / HMAC-SHA256 signatures
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import string
import struct
import time
import urllib.parse
from typing import Any

import requests

USER_AGENT = "APP/com.xiaomi.mihome APPV/10.5.201"
API_BASE = "https://api.io.mi.com/app"
LOGIN_SID = "xiaomiio"
SERVICE_LOGIN = f"https://account.xiaomi.com/pass/serviceLogin?sid={LOGIN_SID}&_json=true"
LONG_POLL_URL = "https://account.xiaomi.com/longPolling/loginUrl"
ALNUM = string.digits + string.ascii_uppercase + string.ascii_lowercase

# Device model prefix used by the original app to pick the underglow controller.
CARLIGHT_PREFIX = "xiaomi.carlight"

# MIoT properties of the underglow controller.
SIID_POWER = 2
PIID_POWER = 1
SIID_BRIGHTNESS = 2
PIID_BRIGHTNESS = 3
SIID_COLOR = 2
PIID_COLOR = 4
SIID_EFFECT = 2
PIID_EFFECT = 6        # bool: 灯效使能（呼吸/跑马灯）
PIID_SPEED = 7         # int 0/1: 0=慢, 1=快
SIID_MODE = 3
PIID_MODE = 10

# Effect ids used by the 2.9.x app.
EFFECT_STEADY = 0      # 常亮
EFFECT_MARQUEE = 3     # 跑马灯（原生呼吸快 + 每秒换色相）
EFFECT_BREATH_SLOW = 4 # 呼吸慢
EFFECT_BREATH_FAST = 5 # 呼吸快
EFFECTS = (EFFECT_STEADY, EFFECT_MARQUEE, EFFECT_BREATH_SLOW, EFFECT_BREATH_FAST)


def effect_flags(effect: int) -> tuple[bool, int]:
    """Return (piid6 bool, piid7 int) for a given effect id."""
    return effect in (EFFECT_MARQUEE, EFFECT_BREATH_SLOW, EFFECT_BREATH_FAST), (
        1 if effect in (EFFECT_MARQUEE, EFFECT_BREATH_FAST) else 0
    )


class MiCloudError(RuntimeError):
    pass


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _b64d(data: str) -> bytes:
    return base64.b64decode(data)


def _strip_prefix(text: str) -> str:
    text = text.strip()
    if text.startswith("&&&START&&&"):
        return text[len("&&&START&&&"):].strip()
    return text


def new_device_id() -> str:
    return "".join(random.choice(ALNUM) for _ in range(16))


class MiCloud:
    """One Xiaomi account session."""

    def __init__(
        self,
        uid: str = "",
        ssecurity: str = "",
        service_token: str = "",
        device_id: str = "",
    ) -> None:
        self.uid = uid or ""
        self.ssecurity = ssecurity or ""
        self.service_token = service_token or ""
        self.device_id = device_id or new_device_id()

    # ------------------------------------------------------------------ crypto
    @staticmethod
    def rc4(key: bytes, data: bytes, drop: int = 1024) -> bytes:
        table = list(range(256))
        j = 0
        for i in range(256):
            j = (j + table[i] + key[i % len(key)]) & 0xFF
            table[i], table[j] = table[j], table[i]
        i = j = 0
        for _ in range(drop):
            i = (i + 1) & 0xFF
            j = (j + table[i]) & 0xFF
            table[i], table[j] = table[j], table[i]
        out = bytearray(len(data))
        for n, byte in enumerate(data):
            i = (i + 1) & 0xFF
            j = (j + table[i]) & 0xFF
            table[i], table[j] = table[j], table[i]
            out[n] = byte ^ table[(table[i] + table[j]) & 0xFF]
        return bytes(out)

    @staticmethod
    def _sign_sha1(path: str, key_b64: str, pairs: list[tuple[str, str]]) -> str:
        # h(): "POST&<path>&k=v...&<key>" -> base64(sha1(...))
        joined = "".join(f"&{k}={v}" for k, v in pairs)
        raw = f"POST&{path}{joined}&{key_b64}"
        return _b64e(hashlib.sha1(raw.encode()).digest())

    def _key_for(self, nonce: str) -> str:
        ssec = _b64d(self.ssecurity)
        nb = _b64d(nonce)
        return _b64e(hashlib.sha256(ssec + nb).digest())

    # ------------------------------------------------------------------- login
    def login_start(self) -> dict[str, Any]:
        """Step 1+2. Returns qr image URL, long-poll URL and deadline."""
        self.device_id = self.device_id or new_device_id()
        sess = requests.Session()
        sess.headers["User-Agent"] = USER_AGENT
        jar = {"deviceId": self.device_id, "sdkVersion": "3.4.1"}

        r = sess.get(SERVICE_LOGIN, cookies=jar, timeout=20)
        r.raise_for_status()
        info = json.loads(_strip_prefix(r.text))
        if not info.get("qs"):
            raise MiCloudError(f"serviceLogin failed: {info}")

        qs = info["qs"]
        sign = info.get("_sign", "")
        callback = info.get("callback", "")
        service_param = ""
        location = info.get("location", "")
        if "serviceParam=" in location:
            service_param = urllib.parse.unquote(
                location.split("serviceParam=", 1)[1].split("&", 1)[0]
            )

        url = (
            f"{LONG_POLL_URL}?_qrsize=240"
            f"&qs={urllib.parse.quote_plus(qs)}"
            f"&bizDeviceType=&callback={urllib.parse.quote_plus(callback)}"
            "&_json=true&theme=&sid=xiaomiio&needTheme=false&showActiveX=false"
            f"&serviceParam={urllib.parse.quote_plus(service_param)}"
            f"&_local=zh_CN&_sign={urllib.parse.quote_plus(sign)}"
            f"&_dc={int(time.time() * 1000)}"
        )
        r2 = sess.get(url, cookies=jar, timeout=20)
        r2.raise_for_status()
        info2 = json.loads(_strip_prefix(r2.text))
        if info2.get("code") != 0 or not info2.get("qr"):
            raise MiCloudError(f"loginUrl failed: {info2}")

        timeout = int(info2.get("timeout") or 300)
        return {
            "qr": info2["qr"],
            "lp": info2["lp"],
            "login_url": info2.get("loginUrl", ""),
            "deadline": time.time() + timeout,
        }

    def login_poll(self, lp: str, wait: int = 25) -> dict[str, Any] | None:
        """Long-poll until scanned. Returns None when nothing happened yet."""
        try:
            r = requests.get(
                lp,
                headers={"User-Agent": USER_AGENT, "Connection": "keep-alive"},
                cookies={"deviceId": self.device_id, "sdkVersion": "3.4.1"},
                timeout=wait + 5,
            )
        except requests.Timeout:
            return None
        info = json.loads(_strip_prefix(r.text))
        if info.get("code") == 0 and info.get("location"):
            return info
        return None

    def login_finish(self, poll_result: dict[str, Any]) -> None:
        """Step 3: follow the redirect and collect serviceToken cookie."""
        location = poll_result["location"]
        sess = requests.Session()
        sess.headers["User-Agent"] = USER_AGENT
        r = sess.get(
            location,
            cookies={"deviceId": self.device_id, "sdkVersion": "3.4.1"},
            timeout=20,
        )
        r.raise_for_status()

        token = sess.cookies.get("serviceToken")
        if not token:
            # Fall back to the token echoed in the final URL.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(r.url).query)
            token = (qs.get("serviceToken") or [""])[0]
        if not token:
            raise MiCloudError("serviceToken missing after redirect")

        self.uid = str(poll_result.get("userId") or "")
        self.ssecurity = str(poll_result.get("ssecurity") or "")
        self.service_token = token
        if not self.uid or not self.ssecurity:
            raise MiCloudError("userId / ssecurity missing in login result")

    # ----------------------------------------------------------------- requests
    def _cookie(self, encrypted: bool) -> str:
        if encrypted:
            return (
                f"userId={self.uid};yetAnotherServiceToken={self.service_token};"
                f"serviceToken={self.service_token};locale=zh_CN;timezone=GMT+8;"
                "is_daylight=1;dst_offset=3600000;channel=MI_APP_STORE"
            )
        return (
            f"PassportDeviceId={self.device_id};userId={self.uid};"
            f"serviceToken={self.service_token};"
        )

    def _body(self, path: str, data: str, encrypted: bool) -> tuple[str, dict[str, str], bytes | None]:
        """Build the form body. Returns (body, headers, rc4_key_or_None)."""
        if not self.ssecurity or not self.service_token:
            raise MiCloudError("not logged in")
        rc4_key: bytes | None = None

        if encrypted:
            # nonce = base64(8 random bytes + 4 bytes minutes)
            nonce = _b64e(os.urandom(8) + struct.pack(">I", int(time.time() * 1000) // 60000))
            key = self._key_for(nonce)
            kb = _b64d(key)
            rc4_key = kb
            rc4_hash = self._sign_sha1(path, key, [("data", data)])
            enc_data = _b64e(self.rc4(kb, data.encode()))
            enc_hash = _b64e(self.rc4(kb, rc4_hash.encode()))
            signature = self._sign_sha1(
                path, key, [("data", enc_data), ("rc4_hash__", enc_hash)]
            )
            pairs = [
                ("data", enc_data),
                ("rc4_hash__", enc_hash),
                ("signature", signature),
                ("ssecurity", self.ssecurity),
                ("_nonce", nonce),
            ]
            headers = {
                "Accept-Encoding": "identity",
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
                "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
                "Cookie": self._cookie(True),
            }
        else:
            nonce = "".join(random.choice(ALNUM) for _ in range(16))
            key = self._key_for(nonce)
            kb = _b64d(key)
            raw = f"{path}&{key}&{nonce}&data={data}"
            signature = _b64e(hmac.new(kb, raw.encode(), hashlib.sha256).digest())
            pairs = [("_nonce", nonce), ("data", data), ("signature", signature)]
            headers = {
                "Accept-Encoding": "identity",
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2",
                "Cookie": self._cookie(False),
            }

        body = "&".join(
            f"{urllib.parse.quote_plus(k)}={urllib.parse.quote_plus(v)}" for k, v in pairs
        )
        return body, headers, rc4_key

    def request(self, path: str, data: str, encrypted: bool = True) -> dict[str, Any]:
        url = API_BASE + path
        body, headers, rc4_key = self._body(path, data, encrypted)
        r = requests.post(url, data=body, headers=headers, timeout=25)
        if r.status_code != 200:
            raise MiCloudError(f"HTTP {r.status_code}: {r.text[:200]}")

        payload = json.loads(r.text)
        if encrypted:
            blob = payload.get("data")
            if not blob or rc4_key is None:
                raise MiCloudError(
                    f"missing encrypted payload: code={payload.get('code')} "
                    f"msg={payload.get('message') or payload.get('desc')}"
                )
            plain = self.rc4(rc4_key, _b64d(blob)).decode()
            payload = json.loads(plain)

        code = payload.get("code", 0)
        if code != 0:
            raise MiCloudError(
                f"cloud code {code}: {payload.get('message') or payload.get('desc')}"
            )
        return payload

    def call(self, path: str, data: str) -> dict[str, Any]:
        """Encrypted first, plaintext fallback (same order as the APK)."""
        try:
            return self.request(path, data, encrypted=True)
        except Exception as first:
            try:
                return self.request(path, data, encrypted=False)
            except Exception as second:
                raise MiCloudError(f"{first} / fallback: {second}") from second

    # -------------------------------------------------------------- high level
    def device_list(self) -> list[dict[str, Any]]:
        payload = self.call(
            "/home/device_list",
            json.dumps({"getVirtualModel": False, "getHuamiDevices": 0}, separators=(",", ":")),
        )
        result = payload.get("result") or {}
        return result.get("list") or []

    def find_carlight(self) -> dict[str, Any] | None:
        for dev in self.device_list():
            if str(dev.get("model", "")).startswith(CARLIGHT_PREFIX):
                return dev
        return None

    def get_power(self, did: int) -> bool | None:
        data = json.dumps(
            {"params": [{"did": str(did), "siid": SIID_POWER, "piid": PIID_POWER}]},
            separators=(",", ":"),
        )
        payload = self.call("/miotspec/prop/get", data)
        for item in payload.get("result") or []:
            if item.get("siid") == SIID_POWER and item.get("piid") == PIID_POWER:
                if item.get("code", 0) == 0:
                    return bool(item.get("value"))
        return None

    def set_color(self, did: int, color: int) -> bool:
        data = json.dumps(
            {
                "params": [
                    {"did": str(did), "siid": SIID_COLOR, "piid": PIID_COLOR, "value": int(color)}
                ]
            },
            separators=(",", ":"),
        )
        payload = self.call("/miotspec/prop/set", data)
        results = payload.get("result") or []
        return bool(results) and all(int(x.get("code", -1)) == 0 for x in results)

    def set_light(
        self,
        did: int,
        on: bool,
        brightness: int = 60,
        color: int = 0xFFFFFF,
        effect: int = EFFECT_STEADY,
        legacy: bool = False,
    ) -> bool:
        """Apply power + brightness + color + effect in one prop/set call.

        Mirrors the 2.9.x app: when on, it sends 3/10, 2/3, 2/4, 2/6, 2/7, 2/1.
        """
        if not on:
            items: list[dict[str, Any]] = [
                {"did": str(did), "siid": SIID_POWER, "piid": PIID_POWER, "value": False}
            ]
        else:
            eff_on, speed = effect_flags(effect)
            items = [
                {"did": str(did), "siid": SIID_MODE, "piid": PIID_MODE, "value": True},
                {"did": str(did), "siid": SIID_BRIGHTNESS, "piid": PIID_BRIGHTNESS, "value": int(brightness)},
                {"did": str(did), "siid": SIID_COLOR, "piid": PIID_COLOR, "value": int(color)},
            ]
            if not legacy:
                items += [
                    {"did": str(did), "siid": SIID_EFFECT, "piid": PIID_EFFECT, "value": eff_on},
                    {"did": str(did), "siid": SIID_EFFECT, "piid": PIID_SPEED, "value": speed},
                ]
            items.append(
                {"did": str(did), "siid": SIID_POWER, "piid": PIID_POWER, "value": True}
            )

        data = json.dumps({"params": items}, separators=(",", ":"))
        payload = self.call("/miotspec/prop/set", data)
        results = payload.get("result") or []
        return bool(results) and all(int(x.get("code", -1)) == 0 for x in results)
