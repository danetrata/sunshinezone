"""Yesterday's energy flows, charge level and prices for the graphs page.

The Fleet API energy history gives the Wh of each 5-minute step, split by
source and destination. The feed turns each step into the mean power over
the step in kW, as the Tesla app draws the graphs. The feed also adds up
the day in kWh.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import tariff

STEP_MINUTES = 5
CHARGE_STEP_MINUTES = 15
GRAPHS_FILE = "graphs.json"
OFF_SWITCH = "graphs.off"

# Each flow adds up these energy history fields, all in Wh.
FLOWS: dict[str, tuple[str, ...]] = {
    "home_from_solar": ("consumer_energy_imported_from_solar",),
    "home_from_battery": ("consumer_energy_imported_from_battery",),
    "home_from_grid": ("consumer_energy_imported_from_grid",),
    "solar_to_home": ("consumer_energy_imported_from_solar",),
    "solar_to_battery": ("battery_energy_imported_from_solar",),
    "solar_to_grid": ("grid_energy_exported_from_solar",),
    "battery_from_solar": ("battery_energy_imported_from_solar",),
    "battery_from_grid": ("battery_energy_imported_from_grid",),
    "grid_from_solar": ("grid_energy_exported_from_solar",),
    "grid_from_battery": ("grid_energy_exported_from_battery",),
    "battery_charge": (
        "battery_energy_imported_from_solar",
        "battery_energy_imported_from_grid",
        "battery_energy_imported_from_generator",
    ),
    "battery_discharge": ("battery_energy_exported",),
    "grid_import": ("grid_energy_imported",),
    "grid_export": (
        "grid_energy_exported_from_solar",
        "grid_energy_exported_from_battery",
        "grid_energy_exported_from_generator",
    ),
    "solar": ("solar_energy_exported",),
    "home": (
        "consumer_energy_imported_from_solar",
        "consumer_energy_imported_from_battery",
        "consumer_energy_imported_from_grid",
        "consumer_energy_imported_from_generator",
    ),
}
TOTALS = (
    "home", "solar", "grid_import", "grid_export", "battery_charge", "battery_discharge",
    "home_from_solar", "home_from_battery", "home_from_grid",
    "solar_to_home", "solar_to_battery", "solar_to_grid",
    "battery_from_solar", "battery_from_grid", "grid_from_solar", "grid_from_battery",
)
SERIES = (
    "home_from_solar", "home_from_battery", "home_from_grid",
    "solar_to_home", "solar_to_battery", "solar_to_grid",
    "battery_charge", "battery_discharge", "grid_import", "grid_export",
)


def day_bounds(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Return local midnight at the start of the day and at the start of the next day."""
    return datetime.combine(day, time(), tz), datetime.combine(day + timedelta(days=1), time(), tz)


def step_count(day: date, tz: ZoneInfo, minutes: int = STEP_MINUTES) -> int:
    """Count the steps of a local day, which a clock change makes 23 or 25 hours long."""
    start, end = day_bounds(day, tz)
    seconds = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
    return int(seconds.total_seconds()) // (minutes * 60)


def place(points: list[dict[str, Any]], day: date, tz: ZoneInfo, minutes: int) -> list[dict[str, Any] | None]:
    """Put each point in the slot its timestamp names, and leave None in a slot with no point."""
    start, _ = day_bounds(day, tz)
    slots: list[dict[str, Any] | None] = [None] * step_count(day, tz, minutes)
    for point in points:
        when = datetime.fromisoformat(point["timestamp"])
        index = int((when - start).total_seconds()) // (minutes * 60)
        if 0 <= index < len(slots):
            slots[index] = point
    return slots


def points_in_day(points: list[dict[str, Any]], day: date, tz: ZoneInfo) -> int:
    return sum(slot is not None for slot in place(points, day, tz, STEP_MINUTES))


def flow_wh(point: dict[str, Any], name: str) -> float:
    return sum(float(point.get(field) or 0) for field in FLOWS[name])


def hourly_prices(
    supply_cents: dict[int, float],
    *,
    retail_adder_cents: float,
    sell_mode: str,
    sell_adder_cents: float = 0.0,
    supply_adjustment_cents: float = 0.0,
) -> tuple[dict[int, float], dict[int, float]]:
    """Build the buy and sell cents for each clock hour with the same tariff the service pushes to Tesla."""
    if not supply_cents:
        return {}, {}
    plan = tariff.build_tariff(
        supply_cents,
        retail_adder_cents=retail_adder_cents,
        sell_mode=sell_mode,
        sell_adder_cents=sell_adder_cents,
        supply_adjustment_cents=supply_adjustment_cents,
    )
    buy = plan["energy_charges"]["Summer"]["rates"]
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    hours = sorted(supply_cents)
    return (
        {h: buy[tariff.period_label(h)] * 100 for h in hours},
        {h: sell[tariff.period_label(h)] * 100 for h in hours},
    )


def build(
    energy_points: list[dict[str, Any]],
    soe_points: list[dict[str, Any]],
    buy: dict[int, float],
    sell: dict[int, float],
    day: date,
    tz: ZoneInfo,
    updated: datetime,
) -> dict[str, Any]:
    """Return the graphs feed for one local day.

    The buy and sell arguments map each clock hour to cents per kWh. A
    5-minute step with no energy point is None in every series, so the steps
    after a gap keep their places.
    """
    start, end = day_bounds(day, tz)
    slots = place(energy_points, day, tz, STEP_MINUTES)
    kw_per_wh = 60 / STEP_MINUTES / 1000
    series = {
        name: [round(flow_wh(p, name) * kw_per_wh, 2) if p is not None else None for p in slots]
        for name in SERIES
    }
    totals = {name: round(sum(flow_wh(p, name) for p in slots if p is not None) / 1000, 1) for name in TOTALS}
    charge = [
        round(float(p["soe"])) if p is not None and p.get("soe") is not None else None
        for p in place(soe_points, day, tz, CHARGE_STEP_MINUTES)
    ]
    prices = []
    hour = start.astimezone(timezone.utc)
    while hour < end.astimezone(timezone.utc):
        local = hour.astimezone(tz)
        if local.hour in buy and local.hour in sell:
            prices.append({"start": local.isoformat(), "buy": round(buy[local.hour], 1), "sell": round(sell[local.hour], 1)})
        hour += timedelta(hours=1)
    return {
        "updated": updated.isoformat(timespec="seconds"),
        "date": day.isoformat(),
        "start": start.isoformat(),
        "step_minutes": STEP_MINUTES,
        "totals": totals,
        "series": series,
        "charge": charge,
        "prices": prices,
    }
