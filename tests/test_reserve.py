import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sunshinezone.config import Config, ReserveConfig, load_reserve
from sunshinezone.reserve import CLEAR, DARK, PARTLY, ReserveRules, choose, classify
from sunshinezone.service import RESERVE_BACKUP_DIR, reserve_once
from sunshinezone.weather import DayOutlook, parse

FIXTURES = Path(__file__).parent / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")
TODAY = date(2026, 12, 10)
RULES = ReserveRules()


def week(*kinds):
    """Build one DayOutlook per kind, from TODAY on."""
    cloud = {CLEAR: 10.0, PARTLY: 50.0, DARK: 95.0}
    return [DayOutlook(TODAY + timedelta(days=i), cloud[k], 0.0, 0.0, 5.0) for i, k in enumerate(kinds)]


def make_config(tmp_path, **reserve_values):
    return Config(
        timezone=CHICAGO,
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
        reserve=ReserveConfig(enabled=True, latitude=41.88, longitude=-87.63, **reserve_values),
    )


class FakeClient:
    def __init__(self, percent):
        self.percent = percent
        self.sent = []

    def site_info(self, site_id):
        return {"backup_reserve_percent": self.percent, "default_real_mode": "autonomous"}

    def set_backup_reserve(self, site_id, percent):
        self.sent.append(percent)
        self.percent = percent


# Forecast parsing

def test_parse_reads_eight_days_of_the_saved_forecast():
    days = parse(json.loads((FIXTURES / "openmeteo_chicago_2026-12-10.json").read_text()))
    assert len(days) == 8 and days[0].day == TODAY
    assert all(d.cloud_pct is not None and 0 <= d.cloud_pct <= 100 for d in days)


def test_parse_averages_cloud_cover_over_daylight_only():
    data = {
        "hourly": {
            "time": ["2026-12-10T00:00", "2026-12-10T12:00", "2026-12-10T13:00"],
            "cloud_cover": [100, 20, 40],
            "is_day": [0, 1, 1],
        },
        "daily": {"time": ["2026-12-10"], "precipitation_sum": [None], "snowfall_sum": [0.0], "shortwave_radiation_sum": [6.0]},
    }
    (day,) = parse(data)
    assert day.cloud_pct == 30.0 and day.rain_mm == 0.0


# Day classes

@pytest.mark.parametrize(
    "cloud, rain, snow, kind",
    [(29.9, 0, 0, CLEAR), (30, 0, 0, PARTLY), (69.9, 0, 0, PARTLY), (70, 0, 0, DARK), (10, 1.0, 0, DARK), (10, 0, 0.5, DARK), (None, 0, 0, DARK)],
)
def test_classify_bands(cloud, rain, snow, kind):
    assert classify(DayOutlook(TODAY, cloud, rain, snow, 5.0), RULES) == kind


# Reserve choice

def test_single_overcast_day_holds_eighty():
    decision = choose(week(DARK, *[CLEAR] * 7), TODAY, RULES)
    assert decision.percent == 80 and decision.reason == "today is overcast or wet"


def test_run_starting_today_holds_one_hundred():
    decision = choose(week(DARK, DARK, *[CLEAR] * 6), TODAY, RULES)
    assert decision.percent == 100 and "Thu 10 Dec" in decision.reason


def test_clear_week_uses_the_clear_reserve():
    assert choose(week(*[CLEAR] * 8), TODAY, RULES).percent == 20


def test_partly_cloudy_week_uses_the_partly_reserve():
    assert choose(week(PARTLY, *[CLEAR] * 7), TODAY, RULES).percent == 35


def test_streak_starting_within_two_days_raises_the_reserve_now():
    decision = choose(week(CLEAR, CLEAR, DARK, DARK, CLEAR, CLEAR, CLEAR, CLEAR), TODAY, RULES)
    assert decision.percent == 100 and "Sat 12 Dec" in decision.reason


def test_streak_further_out_waits():
    assert choose(week(CLEAR, CLEAR, CLEAR, DARK, DARK, CLEAR, CLEAR, CLEAR), TODAY, RULES).percent == 20


def test_one_dark_day_tomorrow_is_not_a_streak():
    assert choose(week(CLEAR, DARK, CLEAR, CLEAR, CLEAR, CLEAR, CLEAR, CLEAR), TODAY, RULES).percent == 20


def test_mostly_dark_week_without_a_near_run_holds_eighty():
    decision = choose(week(CLEAR, CLEAR, CLEAR, DARK, CLEAR, DARK, DARK, DARK), TODAY, RULES)
    assert decision.percent == 80 and "4 of the next 7" in decision.reason


def test_overcast_today_with_clear_tomorrow_is_not_a_run():
    assert choose(week(DARK, CLEAR, DARK, CLEAR, CLEAR, CLEAR, CLEAR, CLEAR), TODAY, RULES).percent == 80


def test_dark_day_past_the_horizon_is_ignored():
    outlook = week(*[CLEAR] * 8) + week(*[DARK] * 9)[8:]
    assert choose(outlook, TODAY, RULES).percent == 20


def test_short_forecast_is_refused():
    with pytest.raises(ValueError):
        choose(week(*[CLEAR] * 7), TODAY, RULES)


# Config

def test_config_refuses_a_horizon_under_a_week():
    with pytest.raises(ValueError):
        load_reserve({"horizon_days": 6})


def test_config_needs_a_location_when_enabled():
    with pytest.raises(ValueError):
        load_reserve({"enabled": True})


def test_config_refuses_unknown_keys():
    with pytest.raises(ValueError):
        load_reserve({"dark_pct": 90})


def test_config_refuses_percents_out_of_order():
    with pytest.raises(ValueError):
        load_reserve({"partly_percent": 90, "dark_percent": 80})


@pytest.mark.parametrize("value", [81, 90, 99])
def test_config_refuses_a_percent_tesla_would_cut_to_eighty(value):
    with pytest.raises(ValueError):
        load_reserve({"streak_percent": value})


def test_config_accepts_eighty_and_one_hundred():
    rules = load_reserve({"dark_percent": 80, "streak_percent": 100}).rules
    assert (rules.dark_percent, rules.streak_percent) == (80, 100)


# Sending the reserve

def at(hour):
    return datetime(2026, 12, 10, hour, 2, tzinfo=CHICAGO)


def test_raise_is_sent_at_any_hour_and_backs_up_first(tmp_path):
    cfg, client = make_config(tmp_path), FakeClient(20)
    result = reserve_once(cfg, push=True, now=at(2), outlook=week(DARK, *[CLEAR] * 7), client=client)
    assert result.sent and client.sent == [80]
    assert len(list((tmp_path / RESERVE_BACKUP_DIR).glob("*.json"))) == 1


def test_matching_reserve_sends_nothing(tmp_path):
    cfg, client = make_config(tmp_path), FakeClient(80)
    reserve_once(cfg, push=True, now=at(9), outlook=week(DARK, *[CLEAR] * 7), client=client)
    assert client.sent == []


def test_lowering_waits_for_the_morning_then_happens_once_a_day(tmp_path):
    cfg, client = make_config(tmp_path), FakeClient(90)
    clear = week(*[CLEAR] * 8)
    assert not reserve_once(cfg, push=True, now=at(5), outlook=clear, client=client).sent
    assert reserve_once(cfg, push=True, now=at(6), outlook=clear, client=client).sent
    client.percent = 90
    assert not reserve_once(cfg, push=True, now=at(9), outlook=clear, client=client).sent
    assert client.sent == [20]


def test_dry_run_reads_nothing_from_tesla(tmp_path):
    result = reserve_once(make_config(tmp_path), push=False, now=at(9), outlook=week(*[CLEAR] * 8), client=None)
    assert result.decision.percent == 20 and not result.sent


def test_reserve_backups_stay_out_of_the_rate_plan_backups(tmp_path):
    from sunshinezone.service import list_backups

    cfg = make_config(tmp_path)
    reserve_once(cfg, push=True, now=at(9), outlook=week(DARK, *[CLEAR] * 7), client=FakeClient(20))
    assert list_backups(cfg) == []
