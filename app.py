"""Underglow relay: Xiaomi MIoT bridge for iPhone Shortcuts + mobile web UI.

Ported from 小米底盘灯Lite v2.9.20:
  * 4 effects: 常亮 / 呼吸慢 / 呼吸快 / 跑马灯
  * HS color wheel + value slider
  * 11 presets, brightness, night automation, keepalive, overspeed cutoff
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import secrets
import threading
import time
from typing import Any

import requests
from flask import Flask, Response, jsonify, render_template, request

from miot import (
    CARLIGHT_PREFIX,
    EFFECT_BREATH_FAST,
    EFFECT_BREATH_SLOW,
    EFFECT_MARQUEE,
    EFFECT_STEADY,
    MiCloud,
    MiCloudError,
    new_device_id,
)

DATA_DIR = os.getenv("DATA_DIR", "./data")
RELAY_TOKEN = os.getenv("RELAY_TOKEN", "").strip()
LAT = float(os.getenv("LAT", "39.9042"))
LON = float(os.getenv("LON", "116.4074"))
UTC_OFFSET = float(os.getenv("UTC_OFFSET", "8"))
NIGHT_START = os.getenv("NIGHT_START", "").strip()
NIGHT_END = os.getenv("NIGHT_END", "").strip()
DEFAULT_BRIGHTNESS = int(os.getenv("DEFAULT_BRIGHTNESS", "60"))
DEFAULT_COLOR = int(os.getenv("DEFAULT_COLOR", "16777215"))
KEEPALIVE_DEFAULT = os.getenv("KEEPALIVE", "0") == "1"

PRESETS = [
    ("晶莹白雪", 0xFFFFFF),
    ("极光幻黄", 0xE6C8B2),
    ("温暖香橙", 0xEBAE55),
    ("璀璨洋红", 0xE5908E),
    ("沙粉流金", 0xFDC0A1),
    ("冷杉丛林", 0x29D7A1),
    ("清澈海蓝", 0x0AF5E0),
    ("卡布里蓝", 0x2CD9FF),
    ("静谧星蓝", 0x4A79FF),
    ("迷幻紫雾", 0x8F6BFF),
    ("日出丹霞", 0xF20000),
]

EFFECT_NAMES = {
    EFFECT_STEADY: "常亮",
    EFFECT_BREATH_SLOW: "呼吸慢",
    EFFECT_BREATH_FAST: "呼吸快",
    EFFECT_MARQUEE: "跑马灯",
}
EFFECT_ALIASES = {
    "steady": EFFECT_STEADY,
    "0": EFFECT_STEADY,
    "常亮": EFFECT_STEADY,
    "breath-slow": EFFECT_BREATH_SLOW,
    "slow": EFFECT_BREATH_SLOW,
    "4": EFFECT_BREATH_SLOW,
    "呼吸慢": EFFECT_BREATH_SLOW,
    "breath-fast": EFFECT_BREATH_FAST,
    "fast": EFFECT_BREATH_FAST,
    "5": EFFECT_BREATH_FAST,
    "呼吸快": EFFECT_BREATH_FAST,
    "marquee": EFFECT_MARQUEE,
    "3": EFFECT_MARQUEE,
    "跑马灯": EFFECT_MARQUEE,
}

app = Flask(__name__)
_lock = threading.Lock()
_logs: list[str] = []
_state: dict[str, Any] = {
    "login": "idle",          # idle | pending | ok | expired | error
    "login_message": "",
    "qr_png": None,
    "power": None,
    "power_at": 0.0,
    "generation": 0,
    "marquee_ms": 0,
    "speed": None,
}

# marquee controller
_marquee_lock = threading.Lock()
_marquee_stop = threading.Event()
_marquee_thread: threading.Thread | None = None
_marquee_gen = 0
_marquee_last_error = 0.0

# overspeed controller
_overspeed = {"cut": False, "last_over": 0.0}


def log(msg: str) -> None:
    stamp = time.strftime("%m-%d %H:%M:%S")
    with _lock:
        _logs.append(f"{stamp} {msg}")
        del _logs[:-60]


# ------------------------------------------------------------------ storage
def _path(name: str) -> str:
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, name)


def load_json(name: str, default: dict[str, Any]) -> dict[str, Any]:
    try:
        with open(_path(name), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return {**default, **data}
    except Exception:
        pass
    return dict(default)


def save_json(name: str, data: dict[str, Any]) -> None:
    tmp = _path(name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, _path(name))


SESSION = load_json(
    "session.json",
    {
        "uid": os.getenv("MI_UID", ""),
        "ssecurity": os.getenv("MI_SSECURITY", ""),
        "service_token": os.getenv("MI_SERVICE_TOKEN", ""),
        "device_id": os.getenv("MI_DEVICE_ID", "") or new_device_id(),
        "did": os.getenv("MI_DID", ""),
        "name": "",
        "model": "",
    },
)

SETTINGS = load_json(
    "settings.json",
    {
        "brightness": DEFAULT_BRIGHTNESS,
        "color": DEFAULT_COLOR,
        "effect": EFFECT_STEADY,
        "keepalive": KEEPALIVE_DEFAULT,
        "over_enabled": False,
        "over_kmh": 30,
        "over_calm": 3,
    },
)

cloud = MiCloud(
    uid=SESSION.get("uid", ""),
    ssecurity=SESSION.get("ssecurity", ""),
    service_token=SESSION.get("service_token", ""),
    device_id=SESSION.get("device_id", ""),
)


def logged_in() -> bool:
    return bool(cloud.uid and cloud.ssecurity and cloud.service_token)


def save_session() -> None:
    SESSION["uid"] = cloud.uid
    SESSION["ssecurity"] = cloud.ssecurity
    SESSION["service_token"] = cloud.service_token
    SESSION["device_id"] = cloud.device_id
    save_json("session.json", SESSION)


def authorized() -> bool:
    if not RELAY_TOKEN:
        return True
    supplied = request.headers.get("X-Relay-Token") or request.args.get("token") or ""
    return secrets.compare_digest(supplied, RELAY_TOKEN)


def guard():
    if not authorized():
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    return None


# ------------------------------------------------------------------ colors
def hsv_to_rgb(h: float, s: float, v: float) -> int:
    h = h % 360.0
    c = v * s
    x = c * (1 - abs((h / 60.0) % 2 - 1))
    m = v - c
    if h < 60:
        r, g, b = c, x, 0
    elif h < 120:
        r, g, b = x, c, 0
    elif h < 180:
        r, g, b = 0, c, x
    elif h < 240:
        r, g, b = 0, x, c
    elif h < 300:
        r, g, b = x, 0, c
    else:
        r, g, b = c, 0, x
    return (
        (int(round((r + m) * 255)) << 16)
        | (int(round((g + m) * 255)) << 8)
        | int(round((b + m) * 255))
    )


def rgb_to_hsv(color: int) -> tuple[float, float, float]:
    r = ((color >> 16) & 0xFF) / 255.0
    g = ((color >> 8) & 0xFF) / 255.0
    b = (color & 0xFF) / 255.0
    mx, mn = max(r, g, b), min(r, g, b)
    d = mx - mn
    if d == 0:
        h = 0.0
    elif mx == r:
        h = (60 * ((g - b) / d)) % 360
    elif mx == g:
        h = 60 * ((b - r) / d) + 120
    else:
        h = 60 * ((r - g) / d) + 240
    return h, (0.0 if mx == 0 else d / mx), mx


def parse_color(value: str) -> int:
    text = str(value).strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    number = int(text, 16)
    if not 0 <= number <= 0xFFFFFF:
        raise ValueError("out of range")
    return number


# ------------------------------------------------------------------ marquee
def marquee_running() -> bool:
    return (
        _marquee_thread is not None
        and _marquee_thread.is_alive()
        and int(SETTINGS.get("effect", -1)) == EFFECT_MARQUEE
        and bool(_state.get("power"))
    )


def stop_marquee() -> None:
    global _marquee_gen
    with _marquee_lock:
        _marquee_gen += 1
        _marquee_stop.set()


def start_marquee() -> None:
    """Marquee = native fast breathing + hue +60 deg every second."""
    global _marquee_thread, _marquee_stop
    stop_marquee()
    with _marquee_lock:
        if not SESSION.get("did"):
            return
        _marquee_stop = threading.Event()
        gen = _marquee_gen
        hue, sat, _ = rgb_to_hsv(int(SETTINGS.get("color", DEFAULT_COLOR)))
        if sat < 0.05:
            sat = 1.0
        _marquee_thread = threading.Thread(
            target=_marquee_loop,
            args=(gen, hue, sat, _marquee_stop),
            daemon=True,
        )
        _marquee_thread.start()


def _marquee_loop(gen: int, hue: float, sat: float, stop: threading.Event) -> None:
    global _marquee_last_error
    step = 0
    while not stop.is_set() and gen == _marquee_gen:
        if SETTINGS.get("effect") != EFFECT_MARQUEE or not _state.get("power"):
            return
        color = hsv_to_rgb((hue + step * 60) % 360, sat, 1.0)
        try:
            cloud.set_color(int(SESSION["did"]), color)
            _state["marquee_ms"] = int(time.time() * 1000)
        except Exception as exc:
            if time.time() - _marquee_last_error > 30:
                _marquee_last_error = time.time()
                log(f"跑马灯下发失败：{exc}")
        step += 1
        stop.wait(1.0)


# ------------------------------------------------------------------ apply
def _did() -> int:
    did = str(SESSION.get("did") or "")
    if not did:
        raise MiCloudError("尚未选择设备")
    return int(did)


def apply_light(power: bool = True) -> dict[str, Any]:
    did = _did()
    effect = int(SETTINGS.get("effect", EFFECT_STEADY))
    brightness = int(SETTINGS.get("brightness", DEFAULT_BRIGHTNESS))
    color = int(SETTINGS.get("color", DEFAULT_COLOR))

    if not power or effect != EFFECT_MARQUEE:
        stop_marquee()

    ok = cloud.set_light(did, power, brightness, color, effect)
    if not ok:
        # Older firmware may not know 2/6 & 2/7; retry without them.
        log("灯效参数下发失败，尝试兼容模式")
        ok = cloud.set_light(did, power, brightness, color, effect, legacy=True)

    if ok:
        _state["power"] = bool(power)
        _state["power_at"] = time.time()
        if power and effect == EFFECT_MARQUEE:
            start_marquee()
    if not power:
        _overspeed["cut"] = False
    log(
        f"{'开灯' if power else '关灯'} · {EFFECT_NAMES.get(effect, effect)} "
        f"· {brightness} · #{color:06X} -> {'成功' if ok else '失败'}"
    )
    return {
        "ok": ok,
        "power": power,
        "effect": effect,
        "effect_name": EFFECT_NAMES.get(effect, str(effect)),
        "brightness": brightness,
        "color": color,
        "marquee": marquee_running(),
    }


def apply_color(color: int) -> dict[str, Any]:
    if int(SETTINGS.get("effect", 0)) == EFFECT_MARQUEE:
        SETTINGS["effect"] = EFFECT_STEADY
    SETTINGS["color"] = int(color) & 0xFFFFFF
    save_json("settings.json", SETTINGS)
    return apply_light(True)


def apply_effect(effect: int) -> dict[str, Any]:
    SETTINGS["effect"] = int(effect)
    save_json("settings.json", SETTINGS)
    return apply_light(True)


def reply(payload: dict[str, Any]):
    if request.args.get("fmt") == "text":
        if payload.get("ok"):
            return "OK\n"
        return "FAIL: " + str(payload.get("error") or "unknown") + "\n"
    return jsonify(payload)


# ------------------------------------------------------------------- night
def _sun_times(day: dt.date) -> tuple[float, float]:
    n = day.timetuple().tm_yday
    decl = math.radians(23.44) * math.sin(math.radians(360 / 365 * (n + 284)))
    b = math.radians(360 / 365 * (n - 81))
    eot = 9.87 * math.sin(2 * b) - 7.53 * math.cos(b) - 1.5 * math.sin(b)
    noon = 720 - 4 * LON - eot
    cos_h = (math.sin(math.radians(-0.833)) - math.sin(math.radians(LAT)) * math.sin(decl)) / (
        math.cos(math.radians(LAT)) * math.cos(decl)
    )
    if abs(cos_h) >= 1:
        return float("nan"), float("nan")
    h = math.degrees(math.acos(cos_h))
    return noon - 4 * h, noon + 4 * h


def is_night(now: dt.datetime | None = None) -> bool:
    now = now or dt.datetime.now(dt.timezone(dt.timedelta(hours=UTC_OFFSET)))
    if NIGHT_START and NIGHT_END:
        start = dt.time.fromisoformat(NIGHT_START)
        end = dt.time.fromisoformat(NIGHT_END)
        t = now.time()
        if start <= end:
            return start <= t < end
        return t >= start or t < end
    sunrise, sunset = _sun_times(now.date())
    if math.isnan(sunset):
        return False
    shift = UTC_OFFSET * 60
    sunrise += shift
    sunset += shift
    minutes = now.hour * 60 + now.minute
    return minutes >= sunset or minutes < sunrise


# ---------------------------------------------------------------- overspeed
def speed_report(kmh: float) -> dict[str, Any]:
    _state["speed"] = kmh
    threshold = float(SETTINGS.get("over_kmh", 30))
    calm = float(SETTINGS.get("over_calm", 3))
    if not SETTINGS.get("over_enabled"):
        return {"ok": True, "speed": kmh, "enabled": False, "cut": _overspeed["cut"]}

    if kmh >= threshold:
        _overspeed["last_over"] = time.time()
        if not _overspeed["cut"] and _state.get("power"):
            apply_light(False)
            _overspeed["cut"] = True
            log(f"超速关灯：{kmh:.0f} km/h ≥ {threshold:.0f}")
    else:
        if _overspeed["cut"] and time.time() - max(_overspeed["last_over"], 0) >= calm:
            apply_light(True)
            _overspeed["cut"] = False
            log(f"车速回落，重新开灯：{kmh:.0f} km/h")

    return {
        "ok": True,
        "speed": kmh,
        "enabled": True,
        "threshold": threshold,
        "cut": _overspeed["cut"],
    }


# ---------------------------------------------------------------------- app
@app.get("/healthz")
def healthz():
    return {"ok": True, "logged_in": logged_in()}


@app.get("/")
def index():
    return render_template(
        "index.html",
        token_required=bool(RELAY_TOKEN),
        presets=PRESETS,
        effects=[(EFFECT_NAMES[k], k) for k in (EFFECT_STEADY, EFFECT_BREATH_SLOW, EFFECT_BREATH_FAST, EFFECT_MARQUEE)],
        did=SESSION.get("did", ""),
        name=SESSION.get("name", ""),
    )


@app.get("/api/state")
def api_state():
    bad = guard()
    if bad:
        return bad
    power = _state.get("power")
    if (
        logged_in()
        and SESSION.get("did")
        and time.time() - float(_state.get("power_at") or 0) > 45
    ):
        try:
            power = cloud.get_power(_did())
            _state["power"] = power
            _state["power_at"] = time.time()
        except Exception as exc:
            log(f"读取状态失败：{exc}")
    effect = int(SETTINGS.get("effect", EFFECT_STEADY))
    if power and effect == EFFECT_MARQUEE and not marquee_running():
        start_marquee()
    return jsonify(
        {
            "ok": True,
            "logged_in": logged_in(),
            "uid": SESSION.get("uid", ""),
            "did": SESSION.get("did", ""),
            "name": SESSION.get("name", ""),
            "model": SESSION.get("model", ""),
            "power": power,
            "brightness": SETTINGS.get("brightness"),
            "color": SETTINGS.get("color"),
            "color_hex": f"{int(SETTINGS.get('color', 0)):06X}",
            "effect": effect,
            "effect_name": EFFECT_NAMES.get(effect, str(effect)),
            "marquee": marquee_running(),
            "keepalive": bool(SETTINGS.get("keepalive")),
            "over_enabled": bool(SETTINGS.get("over_enabled")),
            "over_kmh": SETTINGS.get("over_kmh"),
            "speed": _state.get("speed"),
            "night": is_night(),
            "login": _state["login"],
            "login_message": _state["login_message"],
            "has_qr": _state["qr_png"] is not None,
            "logs": _logs[-20:],
        }
    )


@app.post("/api/login/start")
def api_login_start():
    bad = guard()
    if bad:
        return bad
    with _lock:
        _state["generation"] += 1
        generation = _state["generation"]
        _state["login"] = "pending"
        _state["login_message"] = "等待米家扫码"
        _state["qr_png"] = None
    try:
        info = cloud.login_start()
    except Exception as exc:
        with _lock:
            _state["login"] = "error"
            _state["login_message"] = str(exc)
        return jsonify({"ok": False, "error": str(exc)}), 502

    try:
        png = requests.get(info["qr"], timeout=15).content
        with _lock:
            _state["qr_png"] = png
    except Exception as exc:
        with _lock:
            _state["login"] = "error"
            _state["login_message"] = f"二维码下载失败：{exc}"
        return jsonify({"ok": False, "error": str(exc)}), 502

    threading.Thread(
        target=_login_worker,
        args=(info["lp"], info["deadline"], generation),
        daemon=True,
    ).start()
    return jsonify({"ok": True})


def _login_worker(lp: str, deadline: float, generation: int) -> None:
    while time.time() < deadline:
        with _lock:
            if generation != _state["generation"]:
                return
        try:
            remain = max(5, int(deadline - time.time()))
            result = cloud.login_poll(lp, wait=min(25, remain))
        except Exception as exc:
            log(f"登录轮询异常：{exc}")
            time.sleep(2)
            continue
        if not result:
            time.sleep(1)
            continue
        try:
            cloud.login_finish(result)
            device = cloud.find_carlight()
            if device:
                SESSION["did"] = str(device.get("did"))
                SESSION["name"] = device.get("name") or ""
                SESSION["model"] = device.get("model") or ""
            save_session()
            with _lock:
                _state["login"] = "ok"
                _state["login_message"] = (
                    f"已登录 · {SESSION['name']}" if device else "已登录，但没找到底盘灯设备"
                )
                _state["generation"] += 1
            log("登录成功" + (f" · {SESSION['name']}" if device else ""))
        except Exception as exc:
            with _lock:
                _state["login"] = "error"
                _state["login_message"] = str(exc)
            log(f"登录失败：{exc}")
        return

    with _lock:
        if generation == _state["generation"] and _state["login"] == "pending":
            _state["login"] = "expired"
            _state["login_message"] = "二维码已失效，请重新发起登录"


@app.get("/api/login/state")
def api_login_state():
    bad = guard()
    if bad:
        return bad
    return jsonify(
        {
            "ok": True,
            "login": _state["login"],
            "message": _state["login_message"],
            "has_qr": _state["qr_png"] is not None,
            "logged_in": logged_in(),
        }
    )


@app.get("/api/login/qr.png")
def api_login_qr():
    bad = guard()
    if bad:
        return bad
    png = _state.get("qr_png")
    if not png:
        return ("", 404)
    return Response(png, mimetype="image/png", headers={"Cache-Control": "no-store"})


@app.post("/api/logout")
def api_logout():
    bad = guard()
    if bad:
        return bad
    stop_marquee()
    cloud.uid = cloud.ssecurity = cloud.service_token = ""
    SESSION.update({"uid": "", "ssecurity": "", "service_token": ""})
    save_session()
    _state["login"] = "idle"
    _state["power"] = None
    log("已退出小米账号")
    return jsonify({"ok": True})


@app.get("/api/devices")
def api_devices():
    bad = guard()
    if bad:
        return bad
    try:
        devices = cloud.device_list()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    out = [
        {
            "did": str(d.get("did")),
            "name": d.get("name") or "未命名设备",
            "model": d.get("model") or "",
            "online": bool(d.get("online")),
            "carlight": str(d.get("model", "")).startswith(CARLIGHT_PREFIX),
        }
        for d in devices
    ]
    return jsonify({"ok": True, "devices": out, "selected": SESSION.get("did", "")})


@app.post("/api/device")
def api_device():
    bad = guard()
    if bad:
        return bad
    body = request.get_json(silent=True) or {}
    did = str(body.get("did") or "")
    if not did:
        return jsonify({"ok": False, "error": "did required"}), 400
    stop_marquee()
    SESSION["did"] = did
    SESSION["name"] = str(body.get("name") or "")
    SESSION["model"] = str(body.get("model") or "")
    save_session()
    log(f"已选择设备 {SESSION['name'] or did}")
    return jsonify({"ok": True})


# ------------------------------------------------------------------ control
@app.get("/on")
@app.post("/on")
def route_on():
    bad = guard()
    if bad:
        return bad
    if request.args.get("night") in ("1", "true", "yes") and not is_night():
        log("白天，跳过开灯")
        return reply({"ok": True, "skipped": "daytime", "power": False})
    if "brightness" in request.args:
        SETTINGS["brightness"] = max(0, min(100, int(request.args["brightness"])))
    if "color" in request.args:
        SETTINGS["color"] = parse_color(request.args["color"])
    if "effect" in request.args:
        SETTINGS["effect"] = EFFECT_ALIASES.get(request.args["effect"], int(SETTINGS.get("effect", 0)))
    save_json("settings.json", SETTINGS)
    try:
        return reply(apply_light(True))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/off")
@app.post("/off")
def route_off():
    bad = guard()
    if bad:
        return bad
    try:
        return reply(apply_light(False))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/toggle")
@app.post("/toggle")
def route_toggle():
    bad = guard()
    if bad:
        return bad
    try:
        current = _state.get("power")
        if current is None and SESSION.get("did"):
            current = cloud.get_power(_did())
        return reply(apply_light(not bool(current)))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/effect/<name>")
def route_effect(name: str):
    bad = guard()
    if bad:
        return bad
    if name not in EFFECT_ALIASES:
        return reply({"ok": False, "error": "effect must be steady|breath-slow|breath-fast|marquee"})
    try:
        return reply(apply_effect(EFFECT_ALIASES[name]))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/brightness/<int:value>")
def route_brightness(value: int):
    bad = guard()
    if bad:
        return bad
    SETTINGS["brightness"] = max(0, min(100, value))
    save_json("settings.json", SETTINGS)
    log(f"亮度设为 {SETTINGS['brightness']}")
    if _state.get("power"):
        try:
            return reply(apply_light(True))
        except Exception as exc:
            return reply({"ok": False, "error": str(exc)})
    return reply({"ok": True, "brightness": SETTINGS["brightness"]})


@app.route("/api/color", methods=["POST"])
def api_color():
    bad = guard()
    if bad:
        return bad
    body = request.get_json(silent=True) or {}
    try:
        color = parse_color(body.get("hex") or body.get("color") or "")
    except (ValueError, TypeError):
        return reply({"ok": False, "error": "color must be hex like 7A5CFF"})
    try:
        return reply(apply_color(color))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/color/<value>")
def route_color(value: str):
    bad = guard()
    if bad:
        return bad
    try:
        color = parse_color(value)
    except (ValueError, TypeError):
        return reply({"ok": False, "error": "color must be hex like FF8800"})
    try:
        return reply(apply_color(color))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/preset/<int:index>")
def route_preset(index: int):
    bad = guard()
    if bad:
        return bad
    if not 0 <= index < len(PRESETS):
        return reply({"ok": False, "error": "bad index"})
    try:
        return reply(apply_color(PRESETS[index][1]))
    except Exception as exc:
        return reply({"ok": False, "error": str(exc)})


@app.get("/keepalive/<state>")
def route_keepalive(state: str):
    bad = guard()
    if bad:
        return bad
    SETTINGS["keepalive"] = state in ("1", "on", "true", "yes")
    save_json("settings.json", SETTINGS)
    log(f"保活 {'开启' if SETTINGS['keepalive'] else '关闭'}")
    return reply({"ok": True, "keepalive": SETTINGS["keepalive"]})


@app.get("/over/<state>")
def route_over(state: str):
    bad = guard()
    if bad:
        return bad
    SETTINGS["over_enabled"] = state in ("1", "on", "true", "yes")
    save_json("settings.json", SETTINGS)
    log(f"超速关灯 {'开启' if SETTINGS['over_enabled'] else '关闭'}")
    return reply({"ok": True, "over_enabled": SETTINGS["over_enabled"]})


@app.get("/over/threshold/<int:kmh>")
def route_over_threshold(kmh: int):
    bad = guard()
    if bad:
        return bad
    SETTINGS["over_kmh"] = max(0, min(200, kmh))
    save_json("settings.json", SETTINGS)
    log(f"超速阈值设为 {SETTINGS['over_kmh']} km/h")
    return reply({"ok": True, "over_kmh": SETTINGS["over_kmh"]})


@app.get("/speed/<kmh>")
def route_speed(kmh: str):
    bad = guard()
    if bad:
        return bad
    try:
        value = float(kmh)
    except (TypeError, ValueError):
        return reply({"ok": False, "error": "speed must be a number"})
    return reply(speed_report(max(0.0, value)))


@app.get("/status")
def route_status():
    bad = guard()
    if bad:
        return bad
    power = _state.get("power")
    if logged_in() and SESSION.get("did"):
        try:
            power = cloud.get_power(_did())
            _state["power"] = power
            _state["power_at"] = time.time()
        except Exception as exc:
            return reply({"ok": False, "error": str(exc), "power": power})
    effect = int(SETTINGS.get("effect", EFFECT_STEADY))
    return reply(
        {
            "ok": True,
            "power": power,
            "name": SESSION.get("name"),
            "brightness": SETTINGS.get("brightness"),
            "color": SETTINGS.get("color"),
            "effect": effect,
            "effect_name": EFFECT_NAMES.get(effect, str(effect)),
            "marquee": marquee_running(),
            "night": is_night(),
        }
    )


def _keepalive_loop() -> None:
    while True:
        time.sleep(160)
        try:
            if not SETTINGS.get("keepalive") or not logged_in() or not SESSION.get("did"):
                continue
            if not _state.get("power"):
                continue
            apply_light(False)
            time.sleep(1.2)
            apply_light(True)
        except Exception as exc:
            log(f"保活失败：{exc}")


threading.Thread(target=_keepalive_loop, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8787")), threaded=True)
