import json
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sunshinezone import graphs, tariff
from sunshinezone.config import Config, load
from sunshinezone.service import State, graphs_feed, publish_graphs
from sunshinezone.tesla import FleetClient, TokenStore

CHICAGO = ZoneInfo("America/Chicago")
# Real Fleet responses stay on the Mac that runs the tests, because the repository is public.
LOCAL = Path(__file__).parent / "local"
UPDATED = datetime(2026, 12, 14, 1, 2, tzinfo=CHICAGO)


def synthetic_day(day, minutes=5, **fields):
    """Return one point per step of the local day, each holding the given fields."""
    start, end = graphs.day_bounds(day, CHICAGO)
    points, when = [], start.astimezone(timezone.utc)
    while when < end.astimezone(timezone.utc):
        points.append({"timestamp": when.astimezone(CHICAGO).isoformat(), **fields})
        when += timedelta(minutes=minutes)
    return points


def build(energy, soe=(), buy=None, sell=None, day=date(2026, 12, 13)):
    return graphs.build(list(energy), list(soe), buy or {}, sell or {}, day, CHICAGO, UPDATED)


def make_config(tmp_path, **extra):
    return Config(
        timezone=CHICAGO,
        data_dir=tmp_path,
        source="comed",
        retail_adder_cents=6.972,
        sell_mode="supply",
        pjm_pnode_id=1,
        tesla_region="na",
        tesla_redirect_uri="",
        tesla_domain="",
        energy_site_id=42,
        run_minute=2,
        retry_minutes=15,
        sell_adder_cents=1.301,
        supply_adjustment_cents=1.193,
        publish_graphs=True,
        **extra,
    )


class FakeClient:
    def __init__(self, energy, soe=()):
        self.energy, self.soe, self.calls = energy, list(soe), []

    def energy_history(self, site_id, time_zone, day):
        self.calls.append(("energy", day))
        return self.energy

    def soe_history(self, site_id, time_zone, day):
        self.calls.append(("soe", day))
        return self.soe


class NoClient:
    def __getattr__(self, name):
        raise AssertionError(f"the Fleet API was called: {name}")


class NoPrices:
    name = "comed"

    def fetch_day(self, day):
        return None


class CachedOnly:
    name = "comed"

    def fetch_day(self, day):
        raise AssertionError("the price cache should have answered")


def test_watt_hours_become_mean_kilowatts_rounded_to_hundredths():
    energy = synthetic_day(date(2026, 12, 13), consumer_energy_imported_from_grid=123, grid_energy_imported=123)
    energy[0]["consumer_energy_imported_from_solar"] = 200
    feed = build(energy)
    # 123 Wh in 5 minutes is 1.476 kW, and 200 Wh is 2.4 kW.
    assert feed["series"]["home_from_grid"][:2] == [1.48, 1.48]
    assert feed["series"]["home_from_solar"][:2] == [2.4, 0.0]
    assert feed["series"]["solar_to_home"][0] == 2.4
    # 288 steps of 123 Wh is 35.424 kWh, and the solar step adds 0.2 kWh to the house.
    assert feed["totals"]["grid_import"] == 35.4
    assert feed["totals"]["home"] == 35.6


def test_feed_keys_follow_the_plan():
    feed = build(synthetic_day(date(2026, 12, 13)), synthetic_day(date(2026, 12, 13), 15, soe=71.6))
    assert list(feed) == ["updated", "date", "start", "step_minutes", "totals", "series", "charge", "prices"]
    assert feed["updated"] == "2026-12-14T01:02:00-06:00"
    assert (feed["date"], feed["start"], feed["step_minutes"]) == ("2026-12-13", "2026-12-13T00:00:00-06:00", 5)
    assert set(feed["totals"]) == set(graphs.TOTALS) and len(graphs.TOTALS) == 16
    assert list(feed["series"]) == list(graphs.SERIES) and len(graphs.SERIES) == 10
    assert all(len(values) == 288 for values in feed["series"].values())
    assert feed["charge"] == [72] * 96


def test_battery_and_grid_flows_add_their_sources():
    point = {
        "battery_energy_imported_from_solar": 30,
        "battery_energy_imported_from_grid": 12,
        "grid_energy_exported_from_solar": 50,
        "grid_energy_exported_from_battery": 10,
        "battery_energy_exported": 25,
    }
    feed = build(synthetic_day(date(2026, 12, 13), **point))
    assert feed["series"]["battery_charge"][0] == 0.5
    assert feed["series"]["grid_export"][0] == 0.72
    assert feed["series"]["battery_discharge"][0] == 0.3
    assert feed["totals"]["battery_from_grid"] == 3.5
    assert feed["totals"]["grid_from_battery"] == 2.9


@pytest.mark.parametrize(
    "day, steps, start",
    [
        (date(2026, 3, 8), 276, "2026-03-08T00:00:00-06:00"),
        (date(2026, 11, 1), 300, "2026-11-01T00:00:00-05:00"),
        (date(2026, 12, 13), 288, "2026-12-13T00:00:00-06:00"),
    ],
)
def test_a_clock_change_day_has_its_own_step_count(day, steps, start):
    energy = synthetic_day(day, grid_energy_imported=100)
    assert len(energy) == steps
    feed = build(energy, synthetic_day(day, 15, soe=50), day=day)
    assert feed["start"] == start
    assert all(len(values) == steps for values in feed["series"].values())
    assert len(feed["charge"]) == steps // 3
    assert None not in feed["series"]["grid_import"]
    assert graphs.points_in_day(energy, day, CHICAGO) == steps


def test_a_missing_point_leaves_a_null_and_the_other_steps_keep_their_places():
    energy = synthetic_day(date(2026, 12, 13), grid_energy_imported=100)
    for i, point in enumerate(energy):
        point["consumer_energy_imported_from_grid"] = i
    del energy[100]
    feed = build(energy)
    for values in feed["series"].values():
        assert len(values) == 288
        assert values.count(None) == 1 and values[100] is None
    assert feed["series"]["home_from_grid"][101] == round(101 * 12 / 1000, 2)
    assert graphs.points_in_day(energy, date(2026, 12, 13), CHICAGO) == 287


def test_points_outside_the_day_are_left_out():
    day = date(2026, 12, 13)
    energy = synthetic_day(day, grid_energy_imported=100) + synthetic_day(day + timedelta(days=1), grid_energy_imported=100)
    assert build(energy)["totals"]["grid_import"] == 28.8


def test_prices_match_the_tariff_pushed_for_the_day(tmp_path):
    day = date(2026, 12, 13)
    supply = {h: 2.0 + h * 0.37 for h in range(24)}
    supply[3] = -1.5
    cfg = make_config(tmp_path)
    state = State(tmp_path / "state.json")
    state.put_prices("comed", day, supply)
    feed, _ = graphs_feed(cfg, day, UPDATED, client=FakeClient([]), source=CachedOnly(), state=state)

    plan = tariff.build_tariff(
        supply, retail_adder_cents=6.972, sell_mode="supply", sell_adder_cents=1.301, supply_adjustment_cents=1.193
    )
    buy = plan["energy_charges"]["Summer"]["rates"]
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    assert len(feed["prices"]) == 24
    for h, row in enumerate(feed["prices"]):
        assert row["start"] == f"2026-12-13T{h:02d}:00:00-06:00"
        assert row["buy"] == round(buy[tariff.period_label(h)] * 100, 1)
        assert row["sell"] == round(sell[tariff.period_label(h)] * 100, 1)
    assert feed["prices"][0] == {"start": "2026-12-13T00:00:00-06:00", "buy": 10.2, "sell": 4.5}
    # Tesla rounds a negative price up to zero, and the feed shows the same price.
    assert feed["prices"][3]["sell"] == round(max(-1.5 + 1.193 + 1.301, 0), 1)


def test_a_25_hour_day_repeats_the_clock_hour_price():
    supply = {h: float(h) for h in range(24)}
    buy, sell = graphs.hourly_prices(supply, retail_adder_cents=0.0, sell_mode="supply")
    feed = build([], buy=buy, sell=sell, day=date(2026, 11, 1))
    starts = [row["start"] for row in feed["prices"]]
    assert len(starts) == 25
    assert starts[1:3] == ["2026-11-01T01:00:00-05:00", "2026-11-01T01:00:00-06:00"]
    assert feed["prices"][1]["buy"] == feed["prices"][2]["buy"] == 1.0


def test_no_prices_give_an_empty_list(tmp_path):
    feed, _ = graphs_feed(make_config(tmp_path), date(2026, 12, 13), UPDATED, client=FakeClient([]), source=NoPrices())
    assert feed["prices"] == []


def test_the_off_switch_removes_the_file_and_calls_nothing(tmp_path):
    cfg = make_config(tmp_path)
    public = tmp_path / "public"
    public.mkdir()
    (public / "graphs.json").write_text("{}")
    (tmp_path / "graphs.off").touch()
    note = publish_graphs(cfg, UPDATED, client=NoClient(), source=CachedOnly())
    assert not (public / "graphs.json").exists()
    assert "removed" in note
    assert publish_graphs(cfg, UPDATED, client=NoClient(), source=CachedOnly()) == "graphs.off exists, so nothing was written"
    assert not (public / "graphs.json").exists()


def test_yesterday_waits_until_one_in_the_morning(tmp_path):
    note = publish_graphs(make_config(tmp_path), datetime(2026, 12, 14, 0, 2, tzinfo=CHICAGO), client=NoClient())
    assert "01:00" in note
    assert not (tmp_path / "public" / "graphs.json").exists()


def test_a_full_day_is_fetched_once(tmp_path):
    cfg = make_config(tmp_path)
    client = FakeClient(synthetic_day(date(2026, 12, 13), grid_energy_imported=10))
    assert publish_graphs(cfg, UPDATED, client=client, source=NoPrices()) == "wrote 2026-12-13 with 288 of 288 steps"
    written = json.loads((tmp_path / "public" / "graphs.json").read_text())
    assert written["date"] == "2026-12-13"
    assert publish_graphs(cfg, UPDATED + timedelta(hours=1), client=NoClient()) == "2026-12-13 is already written"
    assert len(client.calls) == 2


def test_a_short_day_gets_one_more_try_and_then_stands(tmp_path):
    cfg = make_config(tmp_path)
    short = synthetic_day(date(2026, 12, 13), grid_energy_imported=10)[:-1]
    client = FakeClient(short)
    assert publish_graphs(cfg, UPDATED, client=client, source=NoPrices()).endswith("287 of 288 steps")
    assert publish_graphs(cfg, UPDATED + timedelta(hours=1), client=client, source=NoPrices()).endswith("287 of 288 steps")
    assert publish_graphs(cfg, UPDATED + timedelta(hours=2), client=NoClient()) == "2026-12-13 is already written"
    # The next day starts over.
    assert publish_graphs(cfg, UPDATED + timedelta(days=1), client=client, source=NoPrices()).startswith("wrote 2026-12-14")


def test_a_failed_fetch_keeps_the_last_file(tmp_path):
    cfg = make_config(tmp_path)
    public = tmp_path / "public"
    public.mkdir()
    (public / "graphs.json").write_text('{"date": "2026-12-12"}')

    class Broken:
        def energy_history(self, *args):
            raise OSError("network down")

    with pytest.raises(OSError):
        publish_graphs(cfg, UPDATED, client=Broken(), source=NoPrices())
    assert json.loads((public / "graphs.json").read_text()) == {"date": "2026-12-12"}


def test_history_calls_name_the_end_of_the_day(tmp_path):
    client = FleetClient("id", "secret", "na", TokenStore(tmp_path / "tokens.json"))
    paths = []
    client._call = lambda method, path, body=None: paths.append(path) or {"response": {"time_series": [{"soe": 1}]}}
    assert client.energy_history(42, "America/Chicago", date(2026, 12, 13)) == [{"soe": 1}]
    client.soe_history(42, "America/Chicago", date(2026, 7, 4))
    first, second = (urllib.parse.parse_qs(urllib.parse.urlparse(p).query) for p in paths)
    assert paths[0].startswith("/api/1/energy_sites/42/calendar_history?")
    assert first == {
        "kind": ["energy"], "period": ["day"], "time_zone": ["America/Chicago"], "end_date": ["2026-12-13T23:59:59-06:00"]
    }
    assert (second["kind"], second["end_date"]) == (["soe"], ["2026-07-04T23:59:59-05:00"])


def test_the_config_key_turns_the_graphs_on(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[graphs]\npublish = true\n")
    assert load(str(path)).publish_graphs is True
    path.write_text("")
    assert load(str(path)).publish_graphs is False


@pytest.mark.skipif(not (LOCAL / "energy_2026-12-13.json").exists(), reason="the real 13 Dec 2026 responses are not on this machine")
def test_real_day_matches_the_tesla_app():
    energy = json.loads((LOCAL / "energy_2026-12-13.json").read_text())["response"]["time_series"]
    soe = json.loads((LOCAL / "soe_2026-12-13.json").read_text())["response"]["time_series"]
    feed = build(energy, soe)
    app = {"home": 24.52, "solar": 27.88, "grid_import": 14.15, "grid_export": 13.69, "battery_charge": 7.17, "battery_discharge": 3.34}
    for name, kwh in app.items():
        assert feed["totals"][name] == pytest.approx(kwh, abs=0.1), name
    assert all(None not in values and len(values) == 288 for values in feed["series"].values())
    assert len(feed["charge"]) == 96 and None not in feed["charge"]
