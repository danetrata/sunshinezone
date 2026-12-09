"""Build a Tesla tariff_content_v2 rate plan from 24 hourly prices.

The plan repeats one 24-hour day across the whole week and year, with one
time-of-use period per clock hour. Each push rolls the window forward, so the
hours still ahead today carry today's prices and the hours already past carry
tomorrow's prices. The Powerwall therefore sees the next 24 hours at every push
without the plan depending on Tesla's day-of-week numbering.
"""

from __future__ import annotations

from datetime import datetime

SELL_MODES = ("supply", "retail", "zero")
PLAN_CODE = "SUNSHINEZONE"


def rolling_hours(
    now: datetime, today: dict[int, float], tomorrow: dict[int, float] | None
) -> dict[int, float]:
    """Pick the price for each clock hour from the 24 hours that start at now's hour."""
    result = {}
    for h in range(24):
        if h >= now.hour:
            result[h] = today[h]
        else:
            # Before the next day's prices are out, today's price stands in for tomorrow's.
            result[h] = (tomorrow or today)[h]
    return result


def period_label(hour: int) -> str:
    return f"HOUR_{hour:02d}"


def _dollars(cents: float) -> float:
    # Tesla rounds a negative price up to zero, so the plan does the same openly.
    return round(max(cents, 0.0) / 100, 5)


def _plan(rates: dict[str, float], name: str, utility: str, code: str) -> dict:
    tou_periods = {
        period_label(h): {
            "periods": [
                {
                    "fromDayOfWeek": 0,
                    "toDayOfWeek": 6,
                    "fromHour": h,
                    "fromMinute": 0,
                    "toHour": (h + 1) % 24,
                    "toMinute": 0,
                }
            ]
        }
        for h in range(24)
    }
    return {
        "version": 1,
        "name": name,
        "utility": utility,
        "code": code,
        "currency": "USD",
        "daily_charges": [{"name": "Charge", "amount": 0}],
        "demand_charges": {"ALL": {"rates": {"ALL": 0}}, "Summer": {}, "Winter": {}},
        "energy_charges": {"ALL": {"rates": {"ALL": 0}}, "Summer": {"rates": rates}, "Winter": {}},
        "seasons": {
            "Summer": {
                "fromMonth": 1,
                "fromDay": 1,
                "toMonth": 12,
                "toDay": 31,
                "tou_periods": tou_periods,
            },
            "Winter": {"fromMonth": 0, "fromDay": 0, "toMonth": 0, "toDay": 0, "tou_periods": {}},
        },
    }


def build_tariff(
    hourly_cents: dict[int, float],
    *,
    retail_adder_cents: float,
    sell_mode: str,
    sell_adder_cents: float = 0.0,
    utility: str = "ComEd",
    name: str = "ComEd Hourly Pricing",
) -> dict:
    """Return the tariff_content_v2 object for 24 hourly supply prices in cents per kWh.

    The buy price is the supply price plus the retail adder. The sell price
    follows sell_mode: "supply" credits the supply price plus the sell adder,
    "retail" credits the buy price, and "zero" credits nothing. The sell price
    never exceeds the buy price, because Tesla requires buy to be at least sell.
    """
    if sorted(hourly_cents) != list(range(24)):
        raise ValueError("build_tariff needs a price for each hour 0 to 23")
    if sell_mode not in SELL_MODES:
        raise ValueError(f"sell_mode must be one of {SELL_MODES}, not {sell_mode!r}")

    buy, sell = {}, {}
    for h in range(24):
        supply = hourly_cents[h]
        buy_price = _dollars(supply + retail_adder_cents)
        if sell_mode == "supply":
            sell_price = _dollars(supply + sell_adder_cents)
        elif sell_mode == "retail":
            sell_price = buy_price
        else:
            sell_price = 0.0
        buy[period_label(h)] = buy_price
        sell[period_label(h)] = min(sell_price, buy_price)

    plan = _plan(buy, name, utility, PLAN_CODE)
    plan["sell_tariff"] = _plan(sell, f"{name} (export)", utility, PLAN_CODE)
    return plan


def validate(plan: dict) -> None:
    """Check the rules Tesla documents for a tariff, before the plan leaves the host."""
    for side in (plan, plan["sell_tariff"]):
        periods = side["seasons"]["Summer"]["tou_periods"]
        rates = side["energy_charges"]["Summer"]["rates"]
        if set(periods) != set(rates):
            raise ValueError("every period needs a rate and every rate needs a period")
        covered = sorted(p["periods"][0]["fromHour"] for p in periods.values())
        if covered != list(range(24)):
            raise ValueError(f"the periods leave a gap or overlap: {covered}")
        if any(v < 0 for v in rates.values()):
            raise ValueError("a rate is negative")
    buy = plan["energy_charges"]["Summer"]["rates"]
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    for label, price in sell.items():
        if price > buy[label]:
            raise ValueError(f"{label}: sell {price} exceeds buy {buy[label]}")
