"""Configuration from a TOML file plus secrets from the environment."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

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
    )
