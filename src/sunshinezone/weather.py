"""Daily solar outlook from the Open-Meteo forecast API, which needs no key."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from . import http

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


@dataclass(frozen=True)
class DayOutlook:
    day: date
    # Mean cloud cover over the daylight hours, in percent. None when the forecast has no daylight values.
    cloud_pct: float | None
    rain_mm: float
    snow_cm: float
    radiation_mj: float | None


def fetch(latitude: float, longitude: float, tz: ZoneInfo, days: int) -> list[DayOutlook]:
    data = http.request_json(
        "GET",
        FORECAST_URL,
        params={
            "latitude": f"{latitude:.2f}",
            "longitude": f"{longitude:.2f}",
            "timezone": tz.key,
            "forecast_days": days,
            "hourly": "cloud_cover,is_day",
            "daily": "precipitation_sum,snowfall_sum,shortwave_radiation_sum",
        },
    )
    return parse(data)


def parse(data: dict[str, Any]) -> list[DayOutlook]:
    hourly = data["hourly"]
    daylight: dict[str, list[float]] = defaultdict(list)
    for stamp, cloud, is_day in zip(hourly["time"], hourly["cloud_cover"], hourly["is_day"]):
        if is_day and cloud is not None:
            daylight[stamp[:10]].append(float(cloud))

    daily = data["daily"]
    out = []
    for i, day in enumerate(daily["time"]):
        clouds = daylight.get(day)
        radiation = daily["shortwave_radiation_sum"][i]
        out.append(
            DayOutlook(
                day=date.fromisoformat(day),
                cloud_pct=sum(clouds) / len(clouds) if clouds else None,
                rain_mm=float(daily["precipitation_sum"][i] or 0.0),
                snow_cm=float(daily["snowfall_sum"][i] or 0.0),
                radiation_mj=float(radiation) if radiation is not None else None,
            )
        )
    return out
