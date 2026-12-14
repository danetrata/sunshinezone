"""Configuration from a TOML file plus secrets from the environment."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from zoneinfo import ZoneInfo

from .reserve import ReserveRules
from .tariff import SELL_MODES

DEFAULT_CONFIG = "/config/config.toml"
DEFAULT_DATA_DIR = "/data"
# PJM pricing node of the ComEd transmission zone.
COMED_ZONE_PNODE_ID = 33092371


def secret(name: str) -> str:
    """Read NAME from the environment, or from the file that NAME_FILE names."""
    file_path = os.environ.get(f"{name}_FILE")
    if file_path:
        return Path(file_path).read_text().strip()
    return os.environ.get(name, "").strip()


@dataclass
class ReserveConfig:
    enabled: bool = False
    latitude: float | None = None
    longitude: float | None = None
    # The service raises the reserve at any sync but lowers the reserve only from this local hour on, once a day.
    lower_from_hour: int = 6
    rules: ReserveRules = field(default_factory=ReserveRules)


def load_reserve(raw: dict) -> ReserveConfig:
    names = {f.name for f in fields(ReserveRules)}
    unknown = set(raw) - names - {"enabled", "latitude", "longitude", "lower_from_hour"}
    if unknown:
        raise ValueError(f"unknown keys under [reserve]: {sorted(unknown)}")
    rules = ReserveRules(**{k: type(getattr(ReserveRules, k))(v) for k, v in raw.items() if k in names})
    rules.check()
    cfg = ReserveConfig(
        enabled=bool(raw.get("enabled", False)),
        latitude=float(raw["latitude"]) if "latitude" in raw else None,
        longitude=float(raw["longitude"]) if "longitude" in raw else None,
        lower_from_hour=int(raw.get("lower_from_hour", 6)),
        rules=rules,
    )
    if cfg.enabled and (cfg.latitude is None or cfg.longitude is None):
        raise ValueError("set reserve.latitude and reserve.longitude, or set reserve.enabled = false")
    if not 0 <= cfg.lower_from_hour <= 23:
        raise ValueError("reserve.lower_from_hour must be 0 to 23")
    return cfg


@dataclass
class ConditionsConfig:
    # The airport whose reports give the current conditions, such as KORD.
    station: str | None = None
    # Airports for the nearby observations screen, each as a station and the name the page shows.
    nearby: list[tuple[str, str]] = field(default_factory=list)


def load_conditions(raw: dict) -> ConditionsConfig:
    unknown = set(raw) - {"station", "nearby"}
    if unknown:
        raise ValueError(f"unknown keys under [conditions]: {sorted(unknown)}")
    nearby = []
    for item in raw.get("nearby", []):
        if not (isinstance(item, list) and len(item) == 2 and all(isinstance(v, str) for v in item)):
            raise ValueError('each conditions.nearby entry must be a pair such as ["KMDW", "Midway"]')
        nearby.append((item[0].upper(), item[1]))
    station = raw.get("station")
    return ConditionsConfig(station=station.upper() if station else None, nearby=nearby)


@dataclass
class Config:
    timezone: ZoneInfo
    data_dir: Path
    source: str
    retail_adder_cents: float
    sell_mode: str
    pjm_pnode_id: int
    tesla_region: str
    tesla_redirect_uri: str
    tesla_domain: str
    energy_site_id: int | None
    run_minute: int
    retry_minutes: int
    sell_adder_cents: float = 0.0
    supply_adjustment_cents: float = 0.0
    reserve: ReserveConfig = field(default_factory=ReserveConfig)
    publish_battery: bool = False
    conditions: ConditionsConfig = field(default_factory=ConditionsConfig)
    publish_graphs: bool = False


def load(path: str | None = None) -> Config:
    path = path or os.environ.get("SUNSHINEZONE_CONFIG", DEFAULT_CONFIG)
    raw = tomllib.loads(Path(path).read_text()) if Path(path).exists() else {}
    prices = raw.get("prices", {})
    tesla = raw.get("tesla", {})
    schedule = raw.get("schedule", {})

    source = prices.get("source", "pjm")
    if source not in ("pjm", "comed"):
        raise ValueError(f"prices.source must be pjm or comed, not {source!r}")
    sell_mode = prices.get("sell_mode", "supply")
    if sell_mode not in SELL_MODES:
        raise ValueError(f"prices.sell_mode must be one of {SELL_MODES}, not {sell_mode!r}")

    site = tesla.get("energy_site_id")
    return Config(
        timezone=ZoneInfo(raw.get("timezone", "America/Chicago")),
        data_dir=Path(os.environ.get("SUNSHINEZONE_DATA_DIR", raw.get("data_dir", DEFAULT_DATA_DIR))),
        source=source,
        retail_adder_cents=float(prices.get("retail_adder_cents", 0.0)),
        sell_mode=sell_mode,
        sell_adder_cents=float(prices.get("sell_adder_cents", 0.0)),
        supply_adjustment_cents=float(prices.get("supply_adjustment_cents", 0.0)),
        pjm_pnode_id=int(prices.get("pjm_pnode_id", COMED_ZONE_PNODE_ID)),
        tesla_region=tesla.get("region", "na"),
        tesla_redirect_uri=tesla.get("redirect_uri", ""),
        tesla_domain=tesla.get("domain", ""),
        energy_site_id=int(site) if site else None,
        run_minute=int(schedule.get("run_minute", 2)),
        retry_minutes=int(schedule.get("retry_minutes", 15)),
        reserve=load_reserve(raw.get("reserve", {})),
        publish_battery=bool(raw.get("status", {}).get("publish_battery", False)),
        conditions=load_conditions(raw.get("conditions", {})),
        publish_graphs=bool(raw.get("graphs", {}).get("publish", False)),
    )
