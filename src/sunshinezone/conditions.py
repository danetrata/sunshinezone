"""Current conditions, nearby airport reports, forecast text and an almanac for the web page."""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import http

log = logging.getLogger(__name__)

METAR_URL = "https://aviationweather.gov/api/data/metar"
NWS_POINTS_URL = "https://api.weather.gov/points"
SUN_URL = "https://api.open-meteo.com/v1/forecast"
# The Weather Service asks each client to name itself, and the name carries no personal detail.
HEADERS = {"User-Agent": "sunshinezone weather page", "Accept": "application/geo+json, application/json"}
KNOTS_TO_MPH = 1.15078
HPA_TO_INHG = 0.0295300
# A change of this much over about three hours marks the pressure as rising or falling.
PRESSURE_TREND_INHG = 0.02
# Hourly reports land a few minutes before the hour, so a report 2 hours 50 minutes older counts as three hours.
PRESSURE_TREND_SECONDS = 10200
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

INTENSITY = {"-": "Light ", "+": "Heavy "}
DESCRIPTOR = {"SH": "Showers", "TS": "Thunderstorm", "FZ": "Freezing ", "BL": "Blowing ", "DR": "Drifting ", "MI": "Shallow "}
PHENOMENON = {
    "SN": "Snow", "RA": "Rain", "DZ": "Drizzle", "PL": "Sleet", "GR": "Hail", "GS": "Small Hail", "SG": "Snow Grains",
    "IC": "Ice Crystals", "UP": "Precipitation", "BR": "Mist", "FG": "Fog", "HZ": "Haze", "FU": "Smoke", "DU": "Dust",
    "SA": "Sand", "SQ": "Squalls", "FC": "Funnel Cloud",
}
SKY = {"CLR": "Clear", "SKC": "Clear", "CAVOK": "Clear", "FEW": "Mostly Clear", "SCT": "Partly Cloudy", "BKN": "Mostly Cloudy", "OVC": "Cloudy", "OVX": "Cloudy"}


def fetch_reports(stations: list[str]) -> list[dict[str, Any]]:
    """Airport reports from the last four hours, so the pressure trend can reach three hours back."""
    return http.request_json(
        "GET", METAR_URL, params={"ids": ",".join(stations), "format": "json", "hours": 4}, headers=HEADERS
    ) or []


def latest(reports: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for report in reports:
        station = report.get("icaoId")
        if station and (station not in out or report.get("obsTime", 0) > out[station].get("obsTime", 0)):
            out[station] = report
    return out


def weather_words(wx: str | None, cover: str | None) -> str:
    """Name the first reported weather, such as -SN as Light Snow, or the sky cover when none is reported."""
    if wx:
        token = wx.split()[0]
        words = INTENSITY.get(token[0], "")
        token = token.lstrip("-+")
        if token.startswith("VC"):
            token = token[2:]
        descriptor = ""
        if token[:2] in DESCRIPTOR:
            descriptor, token = DESCRIPTOR[token[:2]], token[2:]
        thing = PHENOMENON.get(token[:2], "")
        if descriptor == "Showers":
            return f"{words}{thing} Showers".strip() if thing else "Showers"
        if descriptor == "Thunderstorm":
            return "Thunderstorm"
        if thing or descriptor:
            return f"{words}{descriptor}{thing}".strip()
    return SKY.get(cover or "", "Cloudy" if cover else "")


def compass(degrees: Any) -> str:
    if not isinstance(degrees, (int, float)):
        return "VAR"
    return COMPASS[int((degrees % 360) / 22.5 + 0.5) % 16]


def fahrenheit(celsius: float | None) -> int | None:
    return round(celsius * 9 / 5 + 32) if celsius is not None else None


def humidity(temp_c: float | None, dew_c: float | None) -> int | None:
    if temp_c is None or dew_c is None:
        return None
    # The Magnus formula with the Alduchov and Eskridge constants.
    def vapor(t: float) -> float:
        return math.exp(17.625 * t / (243.04 + t))

    return round(min(100.0, 100 * vapor(dew_c) / vapor(temp_c)))


def wind_chill(temp_f: int | None, wind_mph: int | None) -> int | None:
    """The National Weather Service wind chill, which applies at 50 F or below with wind over 3 mph."""
    if temp_f is None or wind_mph is None or temp_f > 50 or wind_mph <= 3:
        return temp_f
    v = wind_mph**0.16
    return round(35.74 + 0.6215 * temp_f - 35.75 * v + 0.4275 * temp_f * v)


def ceiling(clouds: list[dict[str, Any]] | None) -> int | None:
    bases = [c.get("base") for c in clouds or [] if c.get("cover") in ("BKN", "OVC", "OVX") and c.get("base") is not None]
    return min(bases) if bases else None


def visibility(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return f"{value:g}"


def current(reports: list[dict[str, Any]], station: str) -> dict[str, Any] | None:
    mine = sorted((r for r in reports if r.get("icaoId") == station), key=lambda r: r.get("obsTime", 0), reverse=True)
    if not mine:
        return None
    now = mine[0]
    temp_f = fahrenheit(now.get("temp"))
    wind_mph = round(now["wspd"] * KNOTS_TO_MPH) if isinstance(now.get("wspd"), (int, float)) else None
    gust_mph = round(now["wgst"] * KNOTS_TO_MPH) if isinstance(now.get("wgst"), (int, float)) else None
    pressure = round(now["altim"] * HPA_TO_INHG, 2) if now.get("altim") is not None else None
    trend = ""
    older = [r for r in mine if now.get("obsTime", 0) - r.get("obsTime", 0) >= PRESSURE_TREND_SECONDS and r.get("altim") is not None]
    if pressure is not None and older:
        change = pressure - older[0]["altim"] * HPA_TO_INHG
        trend = "rising" if change >= PRESSURE_TREND_INHG else "falling" if change <= -PRESSURE_TREND_INHG else "steady"
    return {
        "station": station,
        "time": now.get("reportTime"),
        "weather": weather_words(now.get("wxString"), now.get("cover")),
        "temp_f": temp_f,
        "feels_f": wind_chill(temp_f, wind_mph),
        "dewpoint_f": fahrenheit(now.get("dewp")),
        "humidity": humidity(now.get("temp"), now.get("dewp")),
        "wind": "Calm" if wind_mph == 0 else f"{compass(now.get('wdir'))} {wind_mph}" if wind_mph is not None else None,
        "gust_mph": gust_mph,
        "visibility_mi": visibility(now.get("visib")),
        "ceiling_ft": ceiling(now.get("clouds")),
        "pressure_inhg": pressure,
        "pressure_trend": trend,
    }


def observations(reports: list[dict[str, Any]], nearby: list[tuple[str, str]]) -> list[dict[str, Any]]:
    by_station = latest(reports)
    rows = []
    for station, name in nearby:
        report = by_station.get(station)
        if report is None:
            continue
        wind_mph = round(report["wspd"] * KNOTS_TO_MPH) if isinstance(report.get("wspd"), (int, float)) else None
        rows.append(
            {
                "name": name,
                "temp_f": fahrenheit(report.get("temp")),
                "weather": weather_words(report.get("wxString"), report.get("cover")),
                "wind": "Calm" if wind_mph == 0 else f"{compass(report.get('wdir'))} {wind_mph}" if wind_mph is not None else None,
            }
        )
    return rows


def forecast_text(latitude: float, longitude: float, cache: dict[str, Any], periods: int = 4) -> list[dict[str, str]]:
    """The Weather Service forecast for the next periods, with the forecast address kept in cache between calls."""
    key = f"{latitude:.2f},{longitude:.2f}"
    if cache.get("point") != key or not cache.get("forecast_url"):
        point = http.request_json("GET", f"{NWS_POINTS_URL}/{key}", headers=HEADERS)
        cache["point"], cache["forecast_url"] = key, point["properties"]["forecast"]
    data = http.request_json("GET", cache["forecast_url"], headers=HEADERS)
    return [{"name": p["name"], "text": p["detailedForecast"]} for p in data["properties"]["periods"][:periods]]


def sun_times(latitude: float, longitude: float, tz: ZoneInfo) -> list[dict[str, str]]:
    data = http.request_json(
        "GET",
        SUN_URL,
        params={"latitude": f"{latitude:.2f}", "longitude": f"{longitude:.2f}", "timezone": tz.key, "forecast_days": 2, "daily": "sunrise,sunset"},
    )
    daily = data["daily"]
    return [{"date": d, "sunrise": r, "sunset": s} for d, r, s in zip(daily["time"], daily["sunrise"], daily["sunset"])]


PHASES = ["New", "First", "Full", "Last"]


def phase_time(k: float) -> datetime:
    """The time of the moon phase k from Meeus, Astronomical Algorithms, chapter 49, accurate to minutes."""
    t = k / 1236.85
    jde = 2451550.09766 + 29.530588861 * k + 0.00015437 * t**2 - 0.00000015 * t**3 + 0.00000000073 * t**4
    e = 1 - 0.002516 * t - 0.0000074 * t**2
    r = math.radians
    m = r(2.5534 + 29.1053567 * k - 0.0000014 * t**2 - 0.00000011 * t**3)
    mp = r(201.5643 + 385.81693528 * k + 0.0107582 * t**2 + 0.00001238 * t**3 - 0.000000058 * t**4)
    f = r(160.7108 + 390.67050284 * k - 0.0016118 * t**2 - 0.00000227 * t**3 + 0.000000011 * t**4)
    om = r(124.7746 - 1.56375588 * k + 0.0020672 * t**2 + 0.00000215 * t**3)
    s = math.sin
    quarter = round((k % 1) * 4) % 4
    if quarter in (0, 2):
        a = (-0.40720, 0.17241, 0.01608, 0.01039, 0.00739, -0.00514, 0.00208) if quarter == 0 else (
            -0.40614, 0.17302, 0.01614, 0.01043, 0.00734, -0.00515, 0.00209)
        jde += (
            a[0] * s(mp) + a[1] * e * s(m) + a[2] * s(2 * mp) + a[3] * s(2 * f) + a[4] * e * s(mp - m)
            + a[5] * e * s(mp + m) + a[6] * e * e * s(2 * m) - 0.00111 * s(mp - 2 * f) - 0.00057 * s(mp + 2 * f)
            + 0.00056 * e * s(2 * mp + m) - 0.00042 * s(3 * mp) + 0.00042 * e * s(m + 2 * f)
            + 0.00038 * e * s(m - 2 * f) - 0.00024 * e * s(2 * mp - m) - 0.00017 * s(om)
        )
    else:
        jde += (
            -0.62801 * s(mp) + 0.17172 * e * s(m) - 0.01183 * e * s(mp + m) + 0.00862 * s(2 * mp) + 0.00804 * s(2 * f)
            + 0.00454 * e * s(mp - m) + 0.00204 * e * e * s(2 * m) - 0.0018 * s(mp - 2 * f) - 0.0007 * s(mp + 2 * f)
            - 0.0004 * s(3 * mp) - 0.00034 * e * s(2 * mp - m) + 0.00032 * e * s(m + 2 * f) + 0.00032 * e * s(m - 2 * f)
            - 0.00028 * e * e * s(mp + 2 * m) + 0.00027 * e * s(2 * mp + m) - 0.00017 * s(om)
        )
        w = 0.00306 - 0.00038 * e * math.cos(m) + 0.00026 * math.cos(mp) - 0.00002 * math.cos(mp - m) + 0.00002 * math.cos(mp + m) + 0.00002 * math.cos(2 * f)
        jde += w if quarter == 1 else -w
    return datetime(2000, 1, 1, 12, tzinfo=timezone.utc) + timedelta(days=jde - 2451545.0)


def moon_phases(after: datetime, tz: ZoneInfo, count: int = 4) -> list[dict[str, str]]:
    k = math.floor((after.astimezone(timezone.utc) - datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)).days / 29.530588861 * 4) / 4 - 0.25
    out = []
    while len(out) < count:
        when = phase_time(k)
        if when > after:
            out.append({"phase": PHASES[round((k % 1) * 4) % 4], "date": when.astimezone(tz).date().isoformat()})
        k += 0.25
    return out


def build(
    latitude: float,
    longitude: float,
    tz: ZoneInfo,
    station: str,
    nearby: list[tuple[str, str]],
    now: datetime,
    cache: dict[str, Any],
) -> dict[str, Any]:
    """Collect each screen's data, leaving out a screen whose source fails so the page skips that screen."""
    feed: dict[str, Any] = {"updated": now.isoformat()}
    try:
        reports = fetch_reports([station] + [s for s, _ in nearby if s != station])
        feed["current"] = current(reports, station)
        feed["observations"] = observations(reports, nearby)
    except Exception:
        log.exception("airport reports failed, so the page skips the conditions screens")
    try:
        feed["forecast"] = forecast_text(latitude, longitude, cache)
    except Exception:
        log.exception("the Weather Service forecast failed, so the page skips the forecast text")
    try:
        feed["almanac"] = {"sun": sun_times(latitude, longitude, tz), "moon": moon_phases(now, tz)}
    except Exception:
        log.exception("sunrise and sunset failed, so the page skips the almanac")
    return feed
