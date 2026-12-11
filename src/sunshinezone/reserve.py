"""Choose the Powerwall backup reserve from the solar outlook for today and the week ahead."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from .weather import DayOutlook

CLEAR, PARTLY, DARK = "clear", "partly cloudy", "overcast or wet"
MIN_HORIZON_DAYS = 7
# Open-Meteo forecasts 16 days including today.
MAX_HORIZON_DAYS = 15
# Tesla accepts a reserve from 0 to 80%, or exactly 100%, and cuts any value between to 80%.
TESLA_MAX_PERCENT = 80


@dataclass(frozen=True)
class ReserveRules:
    clear_percent: int = 20
    partly_percent: int = 35
    dark_percent: int = 80
    streak_percent: int = 100
    clear_below_cloud_pct: float = 30.0
    dark_from_cloud_pct: float = 70.0
    dark_below_sun_pct: float = 50.0
    rain_mm: float = 1.0
    snow_cm: float = 0.5
    horizon_days: int = MIN_HORIZON_DAYS
    streak_days: int = 2
    lead_days: int = 2
    week_dark_days: int = 4

    def check(self) -> None:
        values = (self.clear_percent, self.partly_percent, self.dark_percent, self.streak_percent)
        if list(values) != sorted(values) or values[0] < 0:
            raise ValueError("reserve percents must rise from clear to partly to dark to streak")
        if any(v > TESLA_MAX_PERCENT and v != 100 for v in values):
            raise ValueError(f"each reserve percent must be 0 to {TESLA_MAX_PERCENT}, or 100")
        if not MIN_HORIZON_DAYS <= self.horizon_days <= MAX_HORIZON_DAYS:
            raise ValueError(f"reserve.horizon_days must be {MIN_HORIZON_DAYS} to {MAX_HORIZON_DAYS}")
        if not self.clear_below_cloud_pct <= self.dark_from_cloud_pct:
            raise ValueError("reserve.clear_below_cloud_pct must not exceed reserve.dark_from_cloud_pct")

    def percent(self, kind: str) -> int:
        return {CLEAR: self.clear_percent, PARTLY: self.partly_percent, DARK: self.dark_percent}[kind]


def classify(day: DayOutlook, rules: ReserveRules) -> str:
    # A day without daylight values counts as dark, so a forecast gap raises the reserve.
    if day.cloud_pct is None or day.sun_pct is None:
        return DARK
    # Snow on the panels blocks solar whatever the sky does.
    if day.snow_cm >= rules.snow_cm:
        return DARK
    # High thin cloud can read as full cover while most of the sun gets through, so dark needs low solar too.
    dense = day.cloud_pct >= rules.dark_from_cloud_pct or day.rain_mm >= rules.rain_mm
    if dense and day.sun_pct < rules.dark_below_sun_pct:
        return DARK
    if day.cloud_pct < rules.clear_below_cloud_pct:
        return CLEAR
    return PARTLY


@dataclass(frozen=True)
class Decision:
    percent: int
    reason: str
    days: list[tuple[DayOutlook, str]]


def choose(outlook: list[DayOutlook], today: date, rules: ReserveRules) -> Decision:
    window = [d for d in outlook if 0 <= (d.day - today).days <= rules.horizon_days]
    if len(window) != rules.horizon_days + 1 or window[0].day != today:
        raise ValueError(f"the forecast must cover {today} and the {rules.horizon_days} days after it")
    days = [(d, classify(d, rules)) for d in window]
    today_kind = days[0][1]

    run_start, run_len = None, 0
    for offset, (day, kind) in enumerate(days):
        if kind == DARK:
            run_start = run_start or (offset, day.day)
            run_len += 1
            if run_len >= rules.streak_days and run_start[0] <= rules.lead_days:
                return Decision(
                    rules.streak_percent,
                    f"a run of overcast or wet days starts {run_start[1]:%a %d %b}",
                    days,
                )
        else:
            run_start, run_len = None, 0

    ahead = days[1:]
    dark_ahead = sum(1 for _, kind in ahead if kind == DARK)
    if dark_ahead >= rules.week_dark_days:
        return Decision(
            rules.streak_percent,
            f"{dark_ahead} of the next {rules.horizon_days} days are overcast or wet",
            days,
        )
    if today_kind == DARK:
        return Decision(rules.dark_percent, "today is overcast or wet", days)
    return Decision(rules.percent(today_kind), f"today is {today_kind}", days)
