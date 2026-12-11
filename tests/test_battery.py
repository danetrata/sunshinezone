import json
import stat
from zoneinfo import ZoneInfo

import pytest

from sunshinezone.config import Config
from sunshinezone.service import battery_status, publish_battery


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
    live = {"percentage_charged": 76.12991586773624, "battery_power": -1500, "timestamp": "2026-12-11T10:47:10-06:00"}
    status = battery_status(make_config(tmp_path), FakeClient(live))
    assert status == {"percent": 76.1, "reserve": 80, "battery_w": -1500, "updated": "2026-12-11T10:47:10-06:00"}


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
