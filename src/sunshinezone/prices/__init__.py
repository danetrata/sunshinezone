"""Day-ahead hourly price sources and the shared day normalizer."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class PricePoint:
    start: datetime  # timezone-aware start of the hour
    cents_per_kwh: float


class IncompletePrices(Exception):
    pass


# PJM's market day runs on Eastern time, so the last hours of a day west of
# Eastern time arrive with the next day's market results.
MAX_TRAILING_GAP = 3


class PriceSource(Protocol):
    name: str

    def fetch_day(self, day: date) -> list[PricePoint] | None:
        """Return the day's hourly prices, or None when the source has not published them."""


def day_hours(day: date, tz: ZoneInfo) -> list[datetime]:
    """Return the start of every hour of a local day: 23, 24, or 25 entries."""
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    end = start + timedelta(days=1)
    start_utc = start.astimezone(ZoneInfo("UTC"))
    end_utc = datetime(end.year, end.month, end.day, tzinfo=tz).astimezone(ZoneInfo("UTC"))
    hours = []
    t = start_utc
    while t < end_utc:
        hours.append(t.astimezone(tz))
        t += timedelta(hours=1)
    return hours


def normalize_day(
    points: list[PricePoint], day: date, tz: ZoneInfo, *, allow_trailing_gap: bool = False
) -> dict[int, float]:
    """Map a day's prices onto local clock hours 0 to 23.

    The Powerwall tariff has one slot per clock hour. On the autumn DST day the
    repeated hour averages its two prices. On the spring DST day the skipped
    clock hour takes the price of the hour after the skip. With
    allow_trailing_gap, up to MAX_TRAILING_GAP unpublished hours at the end of
    the day are left out of the result.
    """
    by_hour: dict[int, list[float]] = defaultdict(list)
    for p in points:
        local = p.start.astimezone(tz)
        if local.date() != day:
            continue
        by_hour[local.hour].append(p.cents_per_kwh)

    expected = sorted({h.hour for h in day_hours(day, tz)})
    missing = sorted(set(expected) - set(by_hour))
    trailing = (
        allow_trailing_gap
        and 0 < len(missing) <= MAX_TRAILING_GAP
        and len(missing) < len(expected)
        and missing == expected[-len(missing):]
    )
    if missing and not trailing:
        raise IncompletePrices(f"{day}: no price for local hour(s) {missing}")

    result = {h: round(sum(v) / len(v), 4) for h, v in by_hour.items()}
    for h in range(24):
        if h not in result and h not in missing:
            # Only the hour that the spring DST change skips reaches this branch.
            result[h] = result[(h + 1) % 24]
    return result
