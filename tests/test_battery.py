import json
import stat
from zoneinfo import ZoneInfo

import pytest

from datetime import date, datetime

from sunshinezone import tariff
from sunshinezone.config import Config
from sunshinezone.reserve import Decision
from sunshinezone.service import (
    ReserveResult,
    SyncResult,
    battery_status,
    forecast_feed,
    price_feed,
    publish_battery,
)
from sunshinezone.weather import DayOutlook


def make_config(tmp_path):
    return Config(
        timezone=ZoneInfo("America/Chicago"),
        data_dir=tmp_path,
        source="comed",
        retail_adder_cents=0.0,
        sell_mode="supply",
        pjm_pnode_id=1,
        tesla_region="na",
        tesla_redirect_uri="",
        tesla_domain="",
        energy_site_id=42,
        run_minute=2,
        retry_minutes=15,
        publish_battery=True,
    )


class FakeClient:
    def __init__(self, live):
        self.live = live

    def live_status(self, site_id):
        return self.live

    def site_info(self, site_id):
        return {"backup_reserve_percent": 80}


def test_status_rounds_the_charge_and_keeps_the_reserve(tmp_path):
    live = {
        "percentage_charged": 76.12991586773624,
        "battery_power": -1500,
        "grid_power": -2200,
        "timestamp": "2026-12-11T10:47:10-06:00",
    }
    status = battery_status(make_config(tmp_path), FakeClient(live))
    assert status == {
        "percent": 76.1,
        "reserve": 80,
        "battery_w": -1500,
        "grid_w": -2200,
        "updated": "2026-12-11T10:47:10-06:00",
    }


def test_status_without_a_charge_is_refused(tmp_path):
    with pytest.raises(RuntimeError):
        battery_status(make_config(tmp_path), FakeClient({"battery_power": 0}))


def test_publish_writes_a_readable_file_in_the_public_folder_only(tmp_path):
    cfg = make_config(tmp_path)
    (tmp_path / "tokens.json").write_text("{}")
    path = publish_battery(cfg, {"percent": 50.0, "reserve": 80, "battery_w": 0, "updated": "x"})
    assert path == tmp_path / "public" / "battery.json"
    assert json.loads(path.read_text())["percent"] == 50.0
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert sorted(p.name for p in (tmp_path / "public").iterdir()) == ["battery.json"]


CHICAGO = ZoneInfo("America/Chicago")


def sync_result(now, has_tomorrow):
    hourly = {h: float(h) for h in range(24)}
    plan = tariff.build_tariff(hourly, retail_adder_cents=8.0, sell_mode="supply")
    return SyncResult(now, hourly, plan, has_tomorrow, False, True)


def test_price_feed_starts_at_the_current_hour_and_stops_at_midnight_without_tomorrow():
    now = datetime(2026, 12, 11, 21, 30, tzinfo=CHICAGO)
    feed = price_feed(sync_result(now, has_tomorrow=False))
    assert [h["start"] for h in feed["hours"]] == [
        "2026-12-11T21:00:00-06:00",
        "2026-12-11T22:00:00-06:00",
        "2026-12-11T23:00:00-06:00",
    ]
    first = feed["hours"][0]
    assert first["buy"] > first["sell"] > 0


def test_price_feed_runs_a_full_day_with_tomorrow():
    now = datetime(2026, 12, 11, 21, 30, tzinfo=CHICAGO)
    feed = price_feed(sync_result(now, has_tomorrow=True))
    assert len(feed["hours"]) == 24
    assert feed["hours"][-1]["start"] == "2026-12-12T20:00:00-06:00"


def test_forecast_feed_lists_each_day_with_its_kind():
    day = DayOutlook(date(2026, 12, 11), 82.4, 3.06, 0.0, 2.1, 31.7, high_c=2.2, low_c=-6.1)
    result = ReserveResult(Decision(80, "today is overcast or wet", [(day, "overcast or wet")]), 80, False, "")
    feed = forecast_feed(result, datetime(2026, 12, 11, 9, 2, tzinfo=CHICAGO))
    assert feed["reserve"] == 80
    assert feed["days"] == [
        {"date": "2026-12-11", "kind": "overcast or wet", "cloud": 82, "sun": 32, "rain_mm": 3.1, "snow_cm": 0.0, "high_f": 36, "low_f": 21}
    ]
