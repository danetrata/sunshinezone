import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sunshinezone.config import Config, ReserveConfig, load_reserve
from sunshinezone.reserve import CLEAR, DARK, PARTLY, ReserveRules, choose, classify, panels_short
from sunshinezone.service import RESERVE_BACKUP_DIR, reserve_once
from sunshinezone.weather import DayOutlook, clear_sky_ghi, parse

FIXTURES = Path(__file__).parent / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")
TODAY = date(2026, 12, 10)
RULES = ReserveRules()


def week(*kinds):
    """Build one DayOutlook per kind, from TODAY on."""
    cloud = {CLEAR: 10.0, PARTLY: 50.0, DARK: 95.0}
    sun = {CLEAR: 100.0, PARTLY: 70.0, DARK: 30.0}
    return [DayOutlook(TODAY + timedelta(days=i), cloud[k], 0.0, 0.0, 5.0, sun[k]) for i, k in enumerate(kinds)]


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


def test_clear_sky_model_puts_cloudless_days_near_one_hundred_percent():
    days = {d.day: d for d in parse(json.loads((FIXTURES / "openmeteo_chicago_2026-12-10.json").read_text()))}
    # The saved forecast has 1% daylight cloud on 15 Dec and full cover with rain on 14 Dec.
    assert 90 <= days[date(2026, 12, 15)].sun_pct <= 110
    assert days[date(2026, 12, 14)].sun_pct < 50


def test_clear_sky_is_zero_at_night_and_peaks_near_noon():
    utc = ZoneInfo("UTC")
    assert clear_sky_ghi(41.88, -87.63, datetime(2026, 12, 10, 6, tzinfo=utc)) == 0.0
    noon = clear_sky_ghi(41.88, -87.63, datetime(2026, 12, 10, 18, tzinfo=utc))
    assert 300 < noon < 450


def one_day(cloud, is_day, precipitation, radiation):
    return {
        "latitude": 41.88,
        "longitude": -87.63,
        "utc_offset_seconds": -21600,
        "hourly": {
            "time": [f"2026-12-10T{h:02d}:00" for h in range(24)],
            "cloud_cover": cloud,
            "is_day": is_day,
            "shortwave_radiation": radiation,
            "precipitation": precipitation,
        },
        "daily": {"time": ["2026-12-10"], "snowfall_sum": [0.0], "shortwave_radiation_sum": [6.0]},
    }


def test_parse_counts_cloud_and_rain_over_daylight_only():
    is_day = [1 if 7 <= h <= 16 else 0 for h in range(24)]
    cloud = [100 if not d else 20 for d in is_day]
    rain = [3.0 if not d else 0.0 for d in is_day]
    (day,) = parse(one_day(cloud, is_day, rain, [0.0] * 24))
    assert day.cloud_pct == 20.0 and day.rain_mm == 0.0


def test_parse_leaves_the_sun_percent_out_when_radiation_is_missing():
    is_day = [1 if 7 <= h <= 16 else 0 for h in range(24)]
    radiation = [None if h == 12 else 100.0 for h in range(24)]
    (day,) = parse(one_day([50] * 24, is_day, [0.0] * 24, radiation))
    assert day.sun_pct is None and classify(day, RULES) == DARK


# Day classes

@pytest.mark.parametrize(
    "cloud, rain, snow, sun, kind",
    [
        (29.9, 0, 0, 95, CLEAR),
        (30, 0, 0, 80, PARTLY),
        (69.9, 0, 0, 40, PARTLY),
        (70, 0, 0, 49.9, DARK),
        (100, 0, 0, 50, PARTLY),
        (10, 1.0, 0, 40, DARK),
        (10, 1.0, 0, 80, CLEAR),
        (10, 0, 0.5, 95, DARK),
        (None, 0, 0, 95, DARK),
        (10, 0, 0, None, DARK),
    ],
)
def test_classify_bands(cloud, rain, snow, sun, kind):
    assert classify(DayOutlook(TODAY, cloud, rain, snow, 5.0, sun), RULES) == kind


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


def test_four_scattered_dark_days_hold_one_hundred():
    decision = choose(week(CLEAR, DARK, CLEAR, DARK, CLEAR, DARK, CLEAR, DARK), TODAY, RULES)
    assert decision.percent == 100 and "4 of the next 7" in decision.reason


def test_three_scattered_dark_days_follow_today():
    assert choose(week(CLEAR, DARK, CLEAR, DARK, CLEAR, DARK, CLEAR, CLEAR), TODAY, RULES).percent == 20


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

def no_wait(seconds):
    pass


def at(hour):
    return datetime(2026, 12, 10, hour, 2, tzinfo=CHICAGO)


def test_raise_is_sent_at_any_hour_and_backs_up_first(tmp_path):
    cfg, client = make_config(tmp_path), FakeClient(20)
    result = reserve_once(cfg, push=True, now=at(2), outlook=week(DARK, *[CLEAR] * 7), client=client, wait=no_wait)
    assert result.sent and client.sent == [80]
    assert len(list((tmp_path / RESERVE_BACKUP_DIR).glob("*.json"))) == 1


def test_matching_reserve_sends_nothing(tmp_path):
    cfg, client = make_config(tmp_path), FakeClient(80)
    reserve_once(cfg, push=True, now=at(9), outlook=week(DARK, *[CLEAR] * 7), client=client, wait=no_wait)
    assert client.sent == []


def test_lowering_waits_for_the_morning_then_happens_once_a_day(tmp_path):
    cfg, client = make_config(tmp_path), FakeClient(90)
    clear = week(*[CLEAR] * 8)
    assert not reserve_once(cfg, push=True, now=at(5), outlook=clear, client=client, wait=no_wait).sent
    assert reserve_once(cfg, push=True, now=at(6), outlook=clear, client=client, wait=no_wait).sent
    client.percent = 90
    assert not reserve_once(cfg, push=True, now=at(9), outlook=clear, client=client, wait=no_wait).sent
    assert client.sent == [20]


def test_dry_run_reads_nothing_from_tesla(tmp_path):
    result = reserve_once(make_config(tmp_path), push=False, now=at(9), outlook=week(*[CLEAR] * 8), client=None)
    assert result.decision.percent == 20 and not result.sent


def test_reserve_backups_stay_out_of_the_rate_plan_backups(tmp_path):
    from sunshinezone.service import list_backups

    cfg = make_config(tmp_path)
    reserve_once(cfg, push=True, now=at(9), outlook=week(DARK, *[CLEAR] * 7), client=FakeClient(20), wait=no_wait)
    assert list_backups(cfg) == []


def test_parse_reads_the_daily_high_and_low():
    data = one_day([50] * 24, [0] * 7 + [1] * 10 + [0] * 7, [0.0] * 24, [0.0] * 24)
    data["daily"]["temperature_2m_max"] = [3.4]
    data["daily"]["temperature_2m_min"] = [-5.0]
    (day,) = parse(data)
    assert (day.high_c, day.low_c) == (3.4, -5.0)
    assert parse(one_day([50] * 24, [0] * 24, [0.0] * 24, [0.0] * 24))[0].high_c is None


# Checking the panels against the forecast

PANEL_RULES = ReserveRules(panel_watts_per_wm2=12.0)


def sunny_partly_week():
    """A partly cloudy week whose today forecasts 155 W/m2 from 10:00 to 11:00 and 50 W/m2 from 8:00 to 9:00."""
    days = week(*[PARTLY] * 8)
    days[0] = DayOutlook(TODAY, 50.0, 0.0, 0.0, 5.0, 70.0, hourly_wm2={9: 50.0, 11: 155.0})
    return days


class PanelClient(FakeClient):
    def __init__(self, percent, solar_w, readings=12, hour=10):
        super().__init__(percent)
        start = datetime(2026, 12, 10, hour, 0, tzinfo=CHICAGO)
        self.points = [
            {"timestamp": (start + timedelta(minutes=5 * i)).isoformat(), "solar_power": solar_w} for i in range(readings)
        ]

    def power_history(self, site_id, time_zone):
        return self.points


@pytest.mark.parametrize(
    "solar_w, hour_end, short",
    [
        (0.0, 11, True),  # snow on the panels gives 0 W against 1860 W expected
        (464.0, 11, True),  # just under a quarter of the expected output
        (466.0, 11, False),  # just over a quarter
        (0.0, 9, False),  # 50 W/m2 is under the 100 W/m2 floor, so the hour is not judged
        (0.0, 13, False),  # no forecast for the hour
    ],
)
def test_panels_short_needs_real_forecast_sun_and_a_large_shortfall(solar_w, hour_end, short):
    today = sunny_partly_week()[0]
    assert bool(panels_short(today, hour_end, solar_w, PANEL_RULES)) is short


def test_panel_check_is_off_without_a_panel_size():
    assert panels_short(sunny_partly_week()[0], 11, 0.0, RULES) is None


def test_a_panel_shortfall_makes_today_dark():
    decision = choose(sunny_partly_week(), TODAY, PANEL_RULES, panels="the panels made 0 W")
    assert decision.percent == 80 and decision.reason == "the panels made 0 W"
    assert decision.days[0][1] == DARK


def test_a_panel_shortfall_before_a_dark_tomorrow_starts_a_run():
    days = sunny_partly_week()
    days[1] = week(*[DARK] * 8)[1]
    assert choose(days, TODAY, PANEL_RULES, panels="the panels made 0 W").percent == 100


def test_covered_panels_raise_the_reserve(tmp_path):
    cfg = make_config(tmp_path, rules=PANEL_RULES)
    client = PanelClient(35, solar_w=0.0)
    result = reserve_once(cfg, push=True, now=at(11), outlook=sunny_partly_week(), client=client, wait=no_wait)
    assert client.sent == [80]
    assert result.decision.reason == "the panels made 0 W from 10:00 to 11:00 against 1860 W expected"


def test_working_panels_leave_the_forecast_in_charge(tmp_path):
    cfg = make_config(tmp_path, rules=PANEL_RULES)
    client = PanelClient(35, solar_w=1500.0)
    assert not reserve_once(cfg, push=True, now=at(11), outlook=sunny_partly_week(), client=client, wait=no_wait).sent


def test_a_thin_hour_of_readings_is_not_judged(tmp_path):
    cfg = make_config(tmp_path, rules=PANEL_RULES)
    client = PanelClient(35, solar_w=0.0, readings=5)
    assert not reserve_once(cfg, push=True, now=at(11), outlook=sunny_partly_week(), client=client, wait=no_wait).sent


def test_a_failed_panel_read_falls_back_to_the_forecast(tmp_path):
    class Broken(FakeClient):
        def power_history(self, site_id, time_zone):
            raise TimeoutError("read timed out")

    cfg = make_config(tmp_path, rules=PANEL_RULES)
    client = Broken(35)
    result = reserve_once(cfg, push=True, now=at(11), outlook=sunny_partly_week(), client=client, wait=no_wait)
    assert result.decision.percent == 35 and client.sent == []


def test_parse_keeps_the_hourly_forecast_sun():
    radiation = [0.0] * 9 + [150.0, 300.0] + [0.0] * 13
    (day,) = parse(one_day([50] * 24, [0] * 7 + [1] * 10 + [0] * 7, [0.0] * 24, radiation))
    assert day.hourly_wm2[9] == 150.0 and day.hourly_wm2[10] == 300.0


@pytest.mark.parametrize("key, value", [("panel_watts_per_wm2", -1), ("panel_low_pct", 0), ("panel_low_pct", 100), ("panel_min_wm2", 0)])
def test_config_refuses_bad_panel_values(key, value):
    with pytest.raises(ValueError):
        load_reserve({key: value})


# Reading the reserve back

class DroppingClient(FakeClient):
    """Answers each set but drops the first `drops` of them, as Tesla did once on 14 Dec 2026."""

    def __init__(self, percent, drops):
        super().__init__(percent)
        self.drops = drops

    def set_backup_reserve(self, site_id, percent):
        self.sent.append(percent)
        if self.drops:
            self.drops -= 1
        else:
            self.percent = percent


def test_a_dropped_set_is_sent_again(tmp_path):
    cfg, client = make_config(tmp_path), DroppingClient(35, drops=1)
    waits = []
    result = reserve_once(cfg, push=True, now=at(9), outlook=week(DARK, *[CLEAR] * 7), client=client, wait=waits.append)
    assert result.sent and client.sent == [80, 80] and client.percent == 80
    assert waits == [5.0, 5.0]


def test_two_dropped_sets_record_nothing(tmp_path):
    cfg, client = make_config(tmp_path), DroppingClient(90, drops=2)
    result = reserve_once(cfg, push=True, now=at(9), outlook=week(*[CLEAR] * 8), client=client, wait=no_wait)
    assert not result.sent and client.sent == [20, 20]
    assert result.note == "Tesla kept 90% after two sets of 20%"
    # The lowering did not take, so the next sync can lower again.
    client.drops = 0
    assert reserve_once(cfg, push=True, now=at(10), outlook=week(*[CLEAR] * 8), client=client, wait=no_wait).sent
