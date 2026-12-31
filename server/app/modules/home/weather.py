"""首页天气（老系统 Logic/WeatherLogic.cs + Services/WeatherService.cs）。

把天气服务（高德）给的天气描述、气温、风力换成首页用的几样东西：画什么天、日期后面写的那几个字、
小人穿哪一套、问候的小字要不要换成提醒。只是装饰，不进对话、不进模型。

按后台「系统设置」里填的公司所在城市取（同事都在内网，按 IP 查不出城市），全公司共用，30 分钟取一次。
请求里只有城市名、城市编码和 key，不带任何人的信息。城市或 key 没填、连不上、对方报错：都当没有天气，首页照旧。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core import runtime_config
from app.modules.admin_home.logic import cn_now
from app.modules.home.cache import cache
from app.tools import outbound

log = logging.getLogger("rtqen.home.weather")

CONFIG_CITY = "home.weather_city"
CONFIG_KEY = "home.weather_api_key"
API = "https://restapi.amap.com/v3"
FRESH_SECONDS = 30 * 60
RETRY_SECONDS = 10 * 60
# 六级风起算大风
WINDY_LEVEL = 6


@dataclass(frozen=True)
class Now:
    """天气服务给的原始数。text 是天气描述（「小雨」「多云」「中度霾」）；min/max 是今天的最低最高气温；
    yesterday_min 用来看降温（没有就不提醒降温）；wind_level 是风力级数。"""
    city: str
    temp: float
    min: float
    max: float
    yesterday_min: float | None
    text: str
    wind_level: int
    is_day: bool


def kind_of(text: str | None, wind_level: int) -> str:
    """天气描述 → 画什么天。先看雷、雨雪，再看雾霾沙尘、大风，最后看阴晴。"""
    t = text or ""
    if "雷" in t or "冰雹" in t:
        return "storm"
    if "雨夹雪" in t or "冻雨" in t:
        return "rain"
    if "雪" in t:
        return "snow"
    if "雨" in t:
        return "rain"
    if "霾" in t or "沙" in t or "尘" in t:
        return "haze"
    if "雾" in t:
        return "fog"
    if wind_level >= WINDY_LEVEL or any(w in t for w in ("大风", "暴风", "飓风", "龙卷")):
        return "wind"
    if "阴" in t:
        return "overcast"
    if "云" in t:
        return "cloudy"
    if "晴" in t:
        return "clear"
    return "cloudy"


def wind_level_of(power: str | None) -> int:
    """风力：高德给的是「≤3」「4」「4-5」这样的字，取里面最大的数字。"""
    best = 0
    for part in (power or "").replace("~", "-").replace("～", "-").split("-"):
        digits = "".join(ch for ch in part if ch in "0123456789")
        if digits:
            best = max(best, int(digits))
    return best


def outfit_of(kind: str, lo: float, hi: float) -> str:
    """小人穿哪一套：下雨穿雨衣、雾霾戴口罩，其余按今天的最高最低气温（一整天不变）。"""
    if kind in ("rain", "storm"):
        return "rain"
    if kind in ("fog", "haze"):
        return "mask"
    if hi >= 30:
        return "hot"
    if lo < 0:
        return "freezing"
    if lo < 10:
        return "cold"
    if lo < 18:
        return "cool"
    return "normal"


def _round(v: float) -> int:
    """取整。老系统用的 Math.Round 和 Python 的 round 一样，正好一半时取偶数。"""
    return int(round(v))


def tip_of(kind: str, lo: float, hi: float, yesterday_min: float | None) -> str | None:
    """问候的小字换成提醒（只在值得提醒的天气换）；没有就照用模型写的。只说生活。"""
    drop = _round(yesterday_min - lo) if yesterday_min is not None else 0
    fixed = {"storm": "有雷雨，先别急着出门。", "rain": "下雨了，路上慢点，记得带伞。", "snow": "下雪了，路上注意防滑。",
             "haze": "空气不太好，出门戴口罩。", "fog": "今天有雾，开车慢一点。"}
    if kind in fixed:
        return fixed[kind]
    if hi >= 35:
        return "天太热了，多喝水，少晒太阳。"
    if drop >= 8:
        return f"今天降温 {drop}°，多穿点。"
    if lo < 0:
        return "零下了，帽子手套都戴上。"
    if kind == "wind":
        return "风大，多穿点，注意保暖。"
    return None


def build(n: Now) -> dict[str, Any]:
    """给首页的那份。kind：clear / cloudy / overcast / rain / storm / snow / fog / haze / wind；
    outfit：normal / cool 围巾 / cold 羽绒服 / freezing 全套保暖 / hot 短袖草帽 / rain 雨衣 / mask 口罩。"""
    kind = kind_of(n.text, n.wind_level)
    label = "大风" if kind == "wind" and "风" not in n.text else n.text
    return {"city": n.city, "temp": _round(n.temp), "min": _round(n.min), "max": _round(n.max), "kind": kind,
            "label": label, "outfit": outfit_of(kind, n.min, n.max), "veryHot": n.max >= 35, "isDay": n.is_day,
            "tip": tip_of(kind, n.min, n.max, n.yesterday_min)}


# ── 取数 ────────────────────────────────────────────────

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """测试用：换成假的高德。"""
    global _transport
    _transport = transport


_KEY_IN_URL = re.compile(r"([?&]key=)[^&\s\"']+")


class _HideKey(logging.Filter):
    """httpx 自己会把每次请求的完整网址记进日志（INFO），高德的 key 就在网址里：记之前把它盖掉。
    只动发给高德的那几条，别的请求原样。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any("restapi.amap.com" in str(a) for a in record.args):
            record.args = tuple(_KEY_IN_URL.sub(r"\1***", str(a)) if "restapi.amap.com" in str(a) else a
                                for a in record.args)
        return True


_hide_key = _HideKey()
for _name in ("httpx", "httpcore"):
    _lg = logging.getLogger(_name)
    if not any(isinstance(f, _HideKey) for f in _lg.filters):
        _lg.addFilter(_hide_key)


def _get(client: httpx.Client, path: str, params: dict[str, str]) -> dict[str, Any] | None:
    """高德的返回：status 不是 "1" 就是出错了（key 不对、超额度……），info 里写着原因。"""
    resp = client.get(f"{API}{path}", params=params)
    if resp.status_code >= 400:
        # 不用 raise_for_status：它的报错里带着完整网址，网址里有 key，会被写进日志
        log.info("高德天气接口返回 %s", resp.status_code)
        return None
    root = resp.json()
    if isinstance(root, dict) and str(root.get("status")) == "1":
        return root
    log.info("高德天气接口报错：%s", root.get("info") if isinstance(root, dict) else "未知")
    return None


def _num(obj: Any, name: str) -> float | None:
    v = obj.get(name) if isinstance(obj, dict) else None
    try:
        return float(v) if v is not None and not isinstance(v, (list, dict, bool)) else None
    except ValueError:
        return None


def _fetch(city: str, key: str) -> dict[str, Any] | None:
    with httpx.Client(transport=_transport or outbound.PublicTransport(), timeout=httpx.Timeout(8.0, connect=5.0),
                      trust_env=False) as client:
        # 城市名 → 城市编码（adcode），记 7 天
        code_key = "weather-adcode:" + city
        adcode = cache.get(code_key)
        if not adcode:
            d = _get(client, "/config/district", {"keywords": city, "subdistrict": "0", "key": key})
            districts = d.get("districts") if d else None
            if not isinstance(districts, list) or not districts:
                log.info("天气：找不到城市「%s」", city)
                return None
            adcode = districts[0].get("adcode") if isinstance(districts[0], dict) else None
            if not adcode or not isinstance(adcode, str):
                return None
            cache.set(code_key, adcode, 7 * 86400)

        live = _get(client, "/weather/weatherInfo", {"city": adcode, "extensions": "base", "key": key})
        lives = live.get("lives") if live else None
        if not isinstance(lives, list) or not lives or not isinstance(lives[0], dict):
            return None
        now = lives[0]
        text = str(now.get("weather") or "")
        temp = _num(now, "temperature") or 0.0
        wind = wind_level_of(now.get("windpower") if isinstance(now.get("windpower"), str) else None)

        # 今天的最高最低（预报的第一天）；拿不到就用现在的气温
        lo = hi = temp
        fc = _get(client, "/weather/weatherInfo", {"city": adcode, "extensions": "all", "key": key})
        forecasts = fc.get("forecasts") if fc else None
        if isinstance(forecasts, list) and forecasts and isinstance(forecasts[0], dict):
            casts = forecasts[0].get("casts")
            if isinstance(casts, list) and casts:
                day, night = _num(casts[0], "daytemp"), _num(casts[0], "nighttemp")
                if day is not None and night is not None:
                    lo, hi = min(day, night, temp), max(day, night, temp)

    # 降温：高德不给昨天的，自己记着每天的最低气温（服务重启后第一天不提醒降温）
    today = cn_now()
    cache.set(f"weather-min:{city}:{today.date().isoformat()}", lo, 2 * 86400)
    yesterday = cache.get(f"weather-min:{city}:{(today - timedelta(days=1)).date().isoformat()}")
    return build(Now(city, temp, lo, hi, yesterday, text, wind, 6 <= today.hour < 18))


def today(db: Session) -> dict[str, Any] | None:
    city = runtime_config.get_str(db, CONFIG_CITY, "").strip()
    key = runtime_config.get_str(db, CONFIG_KEY, "").strip()
    if not city or not key:
        return None
    ck = "weather:" + city
    if cache.has(ck):
        return cache.get(ck)
    view = None
    try:
        view = _fetch(city, key)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        # 只记是哪一类错：httpx 的报错文字里可能带着网址（网址里有 key）
        log.info("取不到 %s 的天气：%s", city, type(e).__name__)
    # 取不到也记一下，10 分钟内不再去试，免得每个人打开首页都等一次超时
    cache.set(ck, view, FRESH_SECONDS if view is not None else RETRY_SECONDS)
    return view
