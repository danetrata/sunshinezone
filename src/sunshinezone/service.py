"""Fetch prices, build the rolling plan, and push the plan when the plan differs from the last push."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import graphs
from . import reserve as reserve_mod
from . import tariff, weather
from .config import Config, secret
from .http import HttpError
from .prices import IncompletePrices, PriceSource, normalize_day
from .prices.comed import ComEdSource
from .prices.pjm import PjmSource
from .tesla import FleetClient, TokenStore

log = logging.getLogger(__name__)
CACHE_DAYS = 3
BACKUP_DIR = "backups"
FIRST_PUSH_LABEL = "tariff-before-first-push"
# Kept apart from the rate plan backups, because the restore command reads every file there as a rate plan.
RESERVE_BACKUP_DIR = "reserve-backups"
# Only this folder is shared with the public page, so the tokens beside it stay private.
PUBLIC_DIR = "public"
BATTERY_FILE = "battery.json"


def make_source(cfg: Config, name: str | None = None) -> PriceSource:
    name = name or cfg.source
    if name == "comed":
        return ComEdSource()
    return PjmSource(secret("PJM_API_KEY"), cfg.pjm_pnode_id, cfg.timezone)


def make_client(cfg: Config) -> FleetClient:
    client_id = secret("TESLA_CLIENT_ID")
    client_secret = secret("TESLA_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise ValueError("set TESLA_CLIENT_ID and TESLA_CLIENT_SECRET")
    return FleetClient(client_id, client_secret, cfg.tesla_region, TokenStore(cfg.data_dir / "tokens.json"))


class State:
    """Price cache and the digest of the last plan sent, kept in state.json."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
        self.data.setdefault("prices", {})

    def prices(self, source: str, day: date) -> dict[int, float] | None:
        entry = self.data["prices"].get(day.isoformat())
        if not entry or entry["source"] != source:
            return None
        return {int(h): v for h, v in entry["hours"].items()}

    def put_prices(self, source: str, day: date, hours: dict[int, float]) -> None:
        self.data["prices"][day.isoformat()] = {"source": source, "hours": hours}
        keep = sorted(self.data["prices"])[-CACHE_DAYS:]
        self.data["prices"] = {k: self.data["prices"][k] for k in keep}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        os.replace(tmp, self.path)


def day_prices(source: PriceSource, state: State, day: date, cfg: Config) -> dict[int, float] | None:
    """Return a day's prices from the cache, and fetch the day again until every hour is in."""
    cached = state.prices(source.name, day)
    if cached is not None and len(cached) == 24:
        return cached
    try:
        points = source.fetch_day(day)
    except (HttpError, IncompletePrices, OSError):
        if cached is None:
            raise
        log.warning("could not refetch %s for its missing hours, so the cached prices stand", day, exc_info=True)
        return cached
    if not points:
        return cached
    hours = normalize_day(points, day, cfg.timezone, allow_trailing_gap=True)
    if cached is not None and len(hours) <= len(cached):
        return cached
    if cached is not None:
        log.info("backfilled %s hour(s) %s", day, sorted(set(hours) - set(cached)))
    state.put_prices(source.name, day, hours)
    return hours


def digest(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()


@dataclass
class SyncResult:
    now: datetime
    hourly_cents: dict[int, float]
    plan: dict
    has_tomorrow: bool
    pushed: bool
    unchanged: bool


def sync_once(
    cfg: Config,
    *,
    push: bool,
    force: bool = False,
    now: datetime | None = None,
    source: PriceSource | None = None,
    client: FleetClient | None = None,
) -> SyncResult:
    now = (now or datetime.now(cfg.timezone)).astimezone(cfg.timezone)
    source = source or make_source(cfg)
    state = State(cfg.data_dir / "state.json")

    today = day_prices(source, state, now.date(), cfg)
    if today is None:
        raise RuntimeError(f"{source.name} has no prices for {now.date()}")
    tomorrow = day_prices(source, state, now.date() + timedelta(days=1), cfg)

    hourly = tariff.rolling_hours(now, today, tomorrow)
    plan = tariff.build_tariff(
        hourly,
        retail_adder_cents=cfg.retail_adder_cents,
        sell_mode=cfg.sell_mode,
        sell_adder_cents=cfg.sell_adder_cents,
        supply_adjustment_cents=cfg.supply_adjustment_cents,
    )
    tariff.validate(plan)
    plan_digest = digest(plan)
    unchanged = plan_digest == state.data.get("last_digest")

    pushed = False
    if push and (force or not unchanged):
        client = client or make_client(cfg)
        site_id = cfg.energy_site_id or only_site_id(client)
        if not list_backups(cfg):
            path = save_backup(cfg, client, site_id, label=FIRST_PUSH_LABEL)
            log.info("saved the rate plan Tesla held before the first push to %s", path)
        client.set_tariff(site_id, plan)
        state.data["last_digest"] = plan_digest
        state.data["last_push"] = now.isoformat()
        pushed = True
        log.info("pushed the plan to energy site %s", site_id)
    elif push:
        log.info("the plan matches the last push, so nothing was sent")
    state.save()
    return SyncResult(now, hourly, plan, tomorrow is not None, pushed, unchanged)


def only_site_id(client: FleetClient) -> int:
    sites = client.energy_sites()
    if len(sites) != 1:
        ids = [s["energy_site_id"] for s in sites]
        raise RuntimeError(f"found {len(sites)} energy sites {ids}; set tesla.energy_site_id")
    return int(sites[0]["energy_site_id"])


def list_backups(cfg: Config) -> list[Path]:
    folder = cfg.data_dir / BACKUP_DIR
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def save_backup(cfg: Config, client: FleetClient, site_id: int, *, label: str = "tariff") -> Path:
    """Save the rate plan Tesla holds for the site, as the tariff_rate call returns it."""
    folder = cfg.data_dir / BACKUP_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(cfg.timezone).strftime("%Y%m%d-%H%M%S")
    path = folder / f"{label}-{stamp}.json"
    path.write_text(json.dumps(client.get_tariff(site_id), indent=2))
    return path


def backup_plan(saved: Any) -> dict:
    """Return the tariff_content_v2 object inside a saved tariff_rate answer."""
    plan = saved.get("response", saved) if isinstance(saved, dict) else None
    if isinstance(plan, dict):
        plan = plan.get("tariff_content_v2", plan)
    if not isinstance(plan, dict) or "energy_charges" not in plan or "seasons" not in plan:
        raise ValueError("the file does not hold a saved Tesla rate plan")
    return plan


def restore_backup(cfg: Config, client: FleetClient, site_id: int, path: Path) -> dict:
    plan = backup_plan(json.loads(path.read_text()))
    client.set_tariff(site_id, plan)
    # The next sync compares its plan with the last digest, so the digest goes or the hourly plan would count as sent.
    state = State(cfg.data_dir / "state.json")
    state.data.pop("last_digest", None)
    state.data["restored_from"] = path.name
    state.save()
    return plan


@dataclass
class ReserveResult:
    decision: reserve_mod.Decision
    current: int | None
    sent: bool
    note: str


def fetch_outlook(cfg: Config) -> list[weather.DayOutlook]:
    rc = cfg.reserve
    if rc.latitude is None or rc.longitude is None:
        raise ValueError("set reserve.latitude and reserve.longitude")
    return weather.fetch(rc.latitude, rc.longitude, cfg.timezone, rc.rules.horizon_days + 1)


def panel_check(cfg: Config, client: FleetClient, site_id: int, outlook: list[weather.DayOutlook], now: datetime) -> str | None:
    """Compare the panels' mean output over the last full hour with the forecast sun for that hour."""
    rules = cfg.reserve.rules
    today = next((d for d in outlook if d.day == now.date()), None)
    end = now.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=1)
    if not rules.panel_watts_per_wm2 or today is None or start.date() != end.date():
        return None
    if today.hourly_wm2.get(end.hour, 0.0) < rules.panel_min_wm2:
        return None
    watts = []
    for point in client.power_history(site_id, cfg.timezone.key):
        when = datetime.fromisoformat(point["timestamp"])
        if start <= when < end and point.get("solar_power") is not None:
            watts.append(float(point["solar_power"]))
    # Tesla posts the readings a few minutes late, so a thin hour is skipped rather than judged.
    if len(watts) < 6:
        log.info("panels: only %d readings from %s to %s, so the panel check waits", len(watts), f"{start:%H:%M}", f"{end:%H:%M}")
        return None
    mean = sum(watts) / len(watts)
    shortfall = reserve_mod.panels_short(today, end.hour, mean, rules)
    expected = today.hourly_wm2[end.hour] * rules.panel_watts_per_wm2
    log.info("panels: %.0f W from %s to %s against %.0f W expected", mean, f"{start:%H:%M}", f"{end:%H:%M}", expected)
    return shortfall


# Tesla shows a new reserve in site_info within 5 seconds of a set that took.
READ_BACK_SECONDS = 5.0


def held_reserve(client: FleetClient, site_id: int) -> int | None:
    value = client.site_info(site_id).get("backup_reserve_percent")
    return int(round(float(value))) if value is not None else None


def set_and_confirm(client: FleetClient, site_id: int, percent: int, wait=time.sleep) -> int | None:
    """Set the reserve, read the reserve back, and send the set once more when Tesla still holds another value."""
    held = None
    for attempt in (1, 2):
        client.set_backup_reserve(site_id, percent)
        wait(READ_BACK_SECONDS)
        held = held_reserve(client, site_id)
        if held == percent:
            return held
        log.warning("set %s%% on attempt %d, but Tesla still holds %s%%", percent, attempt, held)
    return held


def reserve_once(
    cfg: Config,
    *,
    push: bool,
    now: datetime | None = None,
    outlook: list[weather.DayOutlook] | None = None,
    client: FleetClient | None = None,
    wait=time.sleep,
) -> ReserveResult:
    now = (now or datetime.now(cfg.timezone)).astimezone(cfg.timezone)
    outlook = outlook if outlook is not None else fetch_outlook(cfg)
    if not push:
        decision = reserve_mod.choose(outlook, now.date(), cfg.reserve.rules)
        return ReserveResult(decision, None, False, "dry run: nothing was sent to Tesla")

    client = client or make_client(cfg)
    site_id = cfg.energy_site_id or only_site_id(client)
    try:
        panels = panel_check(cfg, client, site_id, outlook, now)
    except Exception:
        log.exception("panel check failed, so the forecast alone sets the reserve")
        panels = None
    decision = reserve_mod.choose(outlook, now.date(), cfg.reserve.rules, panels)
    info = client.site_info(site_id)
    current = info.get("backup_reserve_percent")
    if current is None:
        raise RuntimeError("site_info has no backup_reserve_percent, so the reserve stays as it is")
    current = int(round(float(current)))

    state = State(cfg.data_dir / "state.json")
    today = now.date().isoformat()
    if decision.percent == current:
        return ReserveResult(decision, current, False, "the reserve already matches")
    lowering = decision.percent < current
    if lowering and now.hour < cfg.reserve.lower_from_hour:
        return ReserveResult(decision, current, False, f"lowering waits until {cfg.reserve.lower_from_hour:02d}:00")
    if lowering and state.data.get("reserve_lowered_on") == today:
        return ReserveResult(decision, current, False, "the reserve was lowered earlier today")

    folder = cfg.data_dir / RESERVE_BACKUP_DIR
    if not (folder.is_dir() and any(folder.glob("*.json"))):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"site-info-before-first-change-{now:%Y%m%d-%H%M%S}.json"
        path.write_text(json.dumps(info, indent=2))
        log.info("saved the site settings Tesla held before the first reserve change to %s", path)

    held = set_and_confirm(client, site_id, decision.percent, wait)
    if held != decision.percent:
        # The next sync sees the old value and tries again, so nothing is recorded as sent.
        log.error("Tesla kept the reserve at %s%% after two sets of %s%%", held, decision.percent)
        return ReserveResult(decision, current, False, f"Tesla kept {held}% after two sets of {decision.percent}%")
    state.data["reserve"] = {"percent": decision.percent, "set_at": now.isoformat(), "reason": decision.reason}
    if lowering:
        state.data["reserve_lowered_on"] = today
    state.save()
    log.info("set the backup reserve from %s%% to %s%% because %s", current, decision.percent, decision.reason)
    return ReserveResult(decision, current, True, f"changed from {current}% to {decision.percent}%")


def battery_status(cfg: Config, client: FleetClient | None = None) -> dict[str, Any]:
    client = client or make_client(cfg)
    site_id = cfg.energy_site_id or only_site_id(client)
    live = client.live_status(site_id)
    charge = live.get("percentage_charged")
    if charge is None:
        raise RuntimeError("live_status has no percentage_charged")
    reserve = client.site_info(site_id).get("backup_reserve_percent")
    power = live.get("battery_power")
    grid = live.get("grid_power")
    return {
        "percent": round(float(charge), 1),
        "reserve": int(round(float(reserve))) if reserve is not None else None,
        # Tesla reports discharge as positive power and charge as negative power.
        "battery_w": int(power) if power is not None else None,
        # Tesla reports power bought from the grid as positive and power sold as negative.
        "grid_w": int(grid) if grid is not None else None,
        "updated": live.get("timestamp"),
    }


def write_public(cfg: Config, name: str, payload: dict[str, Any]) -> Path:
    folder = cfg.data_dir / PUBLIC_DIR
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o755)
    path = folder / name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


def publish_battery(cfg: Config, status: dict[str, Any]) -> Path:
    return write_public(cfg, BATTERY_FILE, status)


def price_feed(result: SyncResult) -> dict[str, Any]:
    """List the buy and sell prices in cents per kWh for each hour from now until the published prices end."""
    buy = result.plan["energy_charges"]["Summer"]["rates"]
    sell = result.plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    start = result.now.replace(minute=0, second=0, microsecond=0)
    hours = []
    for i in range(24):
        hour = start + timedelta(hours=i)
        # Without tomorrow's prices, the plan repeats today's hours after midnight, so the feed stops there.
        if hour.date() != start.date() and not result.has_tomorrow:
            break
        label = tariff.period_label(hour.hour)
        if label not in buy:
            break
        hours.append({"start": hour.isoformat(), "buy": round(buy[label] * 100, 2), "sell": round(sell[label] * 100, 2)})
    return {"updated": result.now.isoformat(), "hours": hours}


def forecast_feed(result: ReserveResult, now: datetime) -> dict[str, Any]:
    def number(value: float | None) -> float | None:
        return round(value) if value is not None else None

    def fahrenheit(celsius: float | None) -> int | None:
        return round(celsius * 9 / 5 + 32) if celsius is not None else None

    return {
        "updated": now.isoformat(),
        "reserve": result.decision.percent,
        "reason": result.decision.reason,
        "days": [
            {
                "date": day.day.isoformat(),
                "kind": kind,
                "cloud": number(day.cloud_pct),
                "sun": number(day.sun_pct),
                "rain_mm": round(day.rain_mm, 1),
                "snow_cm": round(day.snow_cm, 1),
                "high_f": fahrenheit(day.high_c),
                "low_f": fahrenheit(day.low_c),
            }
            for day, kind in result.decision.days
        ],
    }


def graphs_feed(
    cfg: Config,
    day: date,
    now: datetime,
    *,
    client: FleetClient | None = None,
    source: PriceSource | None = None,
    state: State | None = None,
) -> tuple[dict[str, Any], int]:
    """Fetch one day of energy and charge history and build the graphs feed, with the count of energy points."""
    client = client or make_client(cfg)
    site_id = cfg.energy_site_id or only_site_id(client)
    energy = client.energy_history(site_id, cfg.timezone.key, day)
    soe = client.soe_history(site_id, cfg.timezone.key, day)
    state = state or State(cfg.data_dir / "state.json")
    try:
        supply = day_prices(source or make_source(cfg), state, day, cfg) or {}
    except Exception:
        log.warning("no prices for %s, so the graphs feed has none", day, exc_info=True)
        supply = {}
    buy, sell = graphs.hourly_prices(
        supply,
        retail_adder_cents=cfg.retail_adder_cents,
        sell_mode=cfg.sell_mode,
        sell_adder_cents=cfg.sell_adder_cents,
        supply_adjustment_cents=cfg.supply_adjustment_cents,
    )
    feed = graphs.build(energy, soe, buy, sell, day, cfg.timezone, now)
    return feed, graphs.points_in_day(energy, day, cfg.timezone)


# The first try at yesterday waits for this local hour, so Tesla has posted the last steps of the day.
GRAPHS_FROM_HOUR = 1
# A day with fewer energy points than steps gets one more try at the next sync.
GRAPHS_TRIES = 2


def publish_graphs(
    cfg: Config,
    now: datetime,
    *,
    client: FleetClient | None = None,
    source: PriceSource | None = None,
) -> str:
    """Write yesterday's graphs feed once a day, and return a note for the log."""
    path = cfg.data_dir / PUBLIC_DIR / graphs.GRAPHS_FILE
    if (cfg.data_dir / graphs.OFF_SWITCH).exists():
        if path.exists():
            path.unlink()
            return f"{graphs.OFF_SWITCH} exists, so {graphs.GRAPHS_FILE} was removed"
        return f"{graphs.OFF_SWITCH} exists, so nothing was written"
    now = now.astimezone(cfg.timezone)
    if now.hour < GRAPHS_FROM_HOUR:
        return f"yesterday waits until {GRAPHS_FROM_HOUR:02d}:00"
    day = now.date() - timedelta(days=1)
    state = State(cfg.data_dir / "state.json")
    record = state.data.get("graphs") or {}
    same_day = record.get("date") == day.isoformat()
    if same_day and path.exists() and (record.get("complete") or record.get("tries", 0) >= GRAPHS_TRIES):
        return f"{day} is already written"
    tries = record.get("tries", 0) + 1 if same_day else 1
    feed, points = graphs_feed(cfg, day, now, client=client, source=source, state=state)
    steps = graphs.step_count(day, cfg.timezone)
    write_public(cfg, graphs.GRAPHS_FILE, feed)
    state.data["graphs"] = {"date": day.isoformat(), "tries": tries, "complete": points >= steps}
    state.save()
    return f"wrote {day} with {points} of {steps} steps"
