"""Daily solar outlook from the Open-Meteo forecast API, which needs no key."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import http

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


@dataclass(frozen=True)
class DayOutlook:
    day: date
    # Daylight values only, so night cloud and night rain never count against solar.
    cloud_pct: float | None
    rain_mm: float
    snow_cm: float
    radiation_mj: float | None
    # Forecast solar as a percent of the clear-sky solar for the same hours.
    sun_pct: float | None = None
    high_c: float | None = None
    low_c: float | None = None
    # Forecast solar in W/m2 keyed by the local hour that ends each mean, so 11 holds the mean from 10:00 to 11:00.
    hourly_wm2: dict[int, float] = field(default_factory=dict, compare=False, hash=False)


def fetch(latitude: float, longitude: float, tz: ZoneInfo, days: int) -> list[DayOutlook]:
    data = http.request_json(
        "GET",
        FORECAST_URL,
        params={
            "latitude": f"{latitude:.2f}",
            "longitude": f"{longitude:.2f}",
            "timezone": tz.key,
            "forecast_days": days,
            "hourly": "cloud_cover,is_day,shortwave_radiation,precipitation",
            "daily": "snowfall_sum,shortwave_radiation_sum,temperature_2m_max,temperature_2m_min",
        },
    )
    return parse(data)


def clear_sky_ghi(latitude: float, longitude: float, when: datetime) -> float:
    """Clear-sky global horizontal irradiance in W/m2, from the Haurwitz model and the NOAA sun position."""
    when = when.astimezone(timezone.utc)
    hour = when.hour + when.minute / 60
    g = 2 * math.pi / 365 * (when.timetuple().tm_yday - 1 + (hour - 12) / 24)
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.00148 * math.sin(3 * g)
    )
    eqt = 229.18 * (
        0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g) - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g)
    )
    hour_angle = math.radians((hour * 60 + eqt + 4 * longitude) / 4 - 180)
    lat = math.radians(latitude)
    cos_z = math.sin(lat) * math.sin(decl) + math.cos(lat) * math.cos(decl) * math.cos(hour_angle)
    return 1098 * cos_z * math.exp(-0.057 / cos_z) if cos_z > 0 else 0.0


def parse(data: dict[str, Any]) -> list[DayOutlook]:
    hourly = data["hourly"]
    offset = timedelta(seconds=data.get("utc_offset_seconds", 0))
    lat, lon = data["latitude"], data["longitude"]
    clouds: dict[str, list[float]] = defaultdict(list)
    rain: dict[str, float] = defaultdict(float)
    sun: dict[str, float] = defaultdict(float)
    clear: dict[str, float] = defaultdict(float)
    sun_missing: set[str] = set()
    hourly_wm2: dict[str, dict[int, float]] = defaultdict(dict)
    rows = zip(hourly["time"], hourly["cloud_cover"], hourly["is_day"], hourly["shortwave_radiation"], hourly["precipitation"])
    for stamp, cloud, is_day, radiation, precipitation in rows:
        day = stamp[:10]
        # Open-Meteo radiation is the mean of the hour before the stamp, so the sun position is taken mid-hour.
        mid = datetime.fromisoformat(stamp).replace(tzinfo=timezone(offset)) - timedelta(minutes=30)
        clear_value = clear_sky_ghi(lat, lon, mid)
        if radiation is not None:
            hourly_wm2[day][int(stamp[11:13])] = float(radiation)
        if clear_value > 0:
            clear[day] += clear_value
            if radiation is None:
                sun_missing.add(day)
            else:
                sun[day] += float(radiation)
        if is_day:
            if cloud is not None:
                clouds[day].append(float(cloud))
            rain[day] += float(precipitation or 0.0)

    daily = data["daily"]
    highs = daily.get("temperature_2m_max") or [None] * len(daily["time"])
    lows = daily.get("temperature_2m_min") or [None] * len(daily["time"])
    out = []
    for i, day in enumerate(daily["time"]):
        day_clouds = clouds.get(day)
        radiation = daily["shortwave_radiation_sum"][i]
        sun_pct = None
        if clear.get(day) and day not in sun_missing:
            sun_pct = 100 * sun[day] / clear[day]
        out.append(
            DayOutlook(
                day=date.fromisoformat(day),
                cloud_pct=sum(day_clouds) / len(day_clouds) if day_clouds else None,
                rain_mm=rain.get(day, 0.0),
                snow_cm=float(daily["snowfall_sum"][i] or 0.0),
                radiation_mj=float(radiation) if radiation is not None else None,
                sun_pct=sun_pct,
                high_c=float(highs[i]) if highs[i] is not None else None,
                low_c=float(lows[i]) if lows[i] is not None else None,
                hourly_wm2=hourly_wm2.get(day, {}),
            )
        )
    return out
