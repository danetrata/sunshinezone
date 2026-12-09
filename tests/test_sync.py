import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sunshinezone import tariff
from sunshinezone.config import Config
from sunshinezone.prices import IncompletePrices, PricePoint, normalize_day
from sunshinezone.prices.comed import parse_series
from sunshinezone.prices.pjm import parse_items
from sunshinezone.service import sync_once
from sunshinezone.tesla import FleetClient, TokenStore

FIXTURES = Path(__file__).parent / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")


def make_config(tmp_path, **overrides):
    values = dict(
        timezone=CHICAGO,
        data_dir=tmp_path,
        source="comed",
        retail_adder_cents=8.0,
        sell_mode="supply",
        pjm_pnode_id=33092371,
        tesla_region="na",
        tesla_redirect_uri="https://example.test/callback",
        tesla_domain="example.test",
        energy_site_id=42,
        run_minute=2,
        retry_minutes=15,
    )
    values.update(overrides)
    return Config(**values)


def hourly_points(day, prices):
    start = datetime(day.year, day.month, day.day, tzinfo=CHICAGO).astimezone(timezone.utc)
    return [PricePoint(start + timedelta(hours=i), p) for i, p in enumerate(prices)]


class FakeSource:
    name = "fake"

    def __init__(self, days):
        self.days = days
        self.calls = 0

    def fetch_day(self, day):
        self.calls += 1
        return self.days.get(day)


OLD_PLAN = {"code": "OLD", "name": "Old plan", "energy_charges": {"Summer": {"ON_PEAK": 0.3}}, "seasons": {"Summer": {}}}


class FakeClient:
    def __init__(self):
        self.sent = []
        self.reads = 0

    def set_tariff(self, site_id, plan):
        self.sent.append((site_id, plan))

    def get_tariff(self, site_id):
        self.reads += 1
        return {"response": OLD_PLAN}


# ComEd feed

def test_comed_series_reads_hour_endings():
    points = parse_series((FIXTURES / "comed_daynext_2026-12-09.txt").read_text())
    assert len(points) == 24
    # The first label, 12:00 a.m., ends the hour that starts at 11 p.m. the evening before.
    assert points[0].start == datetime(2026, 12, 8, 23, 0, tzinfo=CHICAGO)
    # The site's table for 9 Dec 2026 lists 11.1 cents for the hour ending 7:00 a.m.
    assert points[7].start.hour == 6 and points[7].cents_per_kwh == 11.1
    day = date(2026, 12, 9)
    hours = normalize_day([q for q in points if q.start.date() == day], day, CHICAGO, allow_trailing_gap=True)
    assert hours[6] == 11.1 and sorted(hours) == list(range(23))


def test_comed_series_keeps_the_hour_before_spring_forward():
    # 3:00 a.m. on 14 Mar 2027 ends the hour that starts at 1:00 a.m. standard time.
    points = parse_series("[[Date.UTC(2027,2,14,3,0,0), 4.0]]")
    assert points[0].start == datetime(2027, 3, 14, 1, 0, tzinfo=CHICAGO)


def test_comed_series_accepts_negative_prices():
    points = parse_series("[[Date.UTC(2026,5,1,3,0,0), -1.4]]")
    assert points[0].cents_per_kwh == -1.4
    assert points[0].start.month == 6


# PJM feed

def test_pjm_items_convert_dollars_per_mwh_to_cents_per_kwh():
    items = [
        {"datetime_beginning_utc": "2026-12-09T06:00:00", "pnode_id": 33092371, "total_lmp_da": 27.3},
        {"datetime_beginning_utc": "2026-12-09T07:00:00", "pnode_id": 1, "total_lmp_da": 99.0},
    ]
    points = parse_items(items, 33092371)
    assert len(points) == 1
    assert points[0].cents_per_kwh == pytest.approx(2.73)
    assert points[0].start.astimezone(CHICAGO).hour == 0


# Day normalizer and DST

def test_normalize_refuses_a_missing_hour():
    day = date(2026, 12, 9)
    points = hourly_points(day, [3.0] * 24)[:-1]
    with pytest.raises(IncompletePrices):
        normalize_day(points, day, CHICAGO)



def test_normalize_leaves_out_unpublished_hours_at_the_end_of_the_day():
    day = date(2026, 12, 9)
    points = hourly_points(day, [3.0] * 24)[:-1]
    hours = normalize_day(points, day, CHICAGO, allow_trailing_gap=True)
    assert sorted(hours) == list(range(23))


def test_normalize_refuses_a_gap_before_the_end_of_the_day():
    day = date(2026, 12, 9)
    points = hourly_points(day, [3.0] * 24)
    del points[12]
    with pytest.raises(IncompletePrices):
        normalize_day(points, day, CHICAGO, allow_trailing_gap=True)


def test_normalize_refuses_a_long_trailing_gap():
    day = date(2026, 12, 9)
    points = hourly_points(day, [3.0] * 24)[:-4]
    with pytest.raises(IncompletePrices):
        normalize_day(points, day, CHICAGO, allow_trailing_gap=True)

def test_normalize_spring_forward_fills_the_skipped_hour():
    day = date(2027, 3, 14)
    points = hourly_points(day, [float(i) for i in range(23)])
    hours = normalize_day(points, day, CHICAGO)
    assert len(hours) == 24
    assert hours[2] == hours[3]


def test_normalize_fall_back_averages_the_repeated_hour():
    day = date(2026, 11, 1)
    prices = [float(i) for i in range(25)]
    hours = normalize_day(hourly_points(day, prices), day, CHICAGO)
    assert len(hours) == 24
    assert hours[1] == pytest.approx((1 + 2) / 2)


# Rolling window and plan

def test_rolling_hours_puts_tomorrow_in_the_hours_already_past():
    today = {h: 1.0 for h in range(24)}
    tomorrow = {h: 2.0 for h in range(24)}
    now = datetime(2026, 12, 8, 18, 5, tzinfo=CHICAGO)
    hours = tariff.rolling_hours(now, today, tomorrow)
    assert all(hours[h] == 2.0 for h in range(18))
    assert all(hours[h] == 1.0 for h in range(18, 24))


def test_rolling_hours_without_tomorrow_repeats_today():
    today = {h: float(h) for h in range(24)}
    now = datetime(2026, 12, 8, 9, 0, tzinfo=CHICAGO)
    assert tariff.rolling_hours(now, today, None) == today


@pytest.mark.parametrize("mode", tariff.SELL_MODES)
def test_plan_passes_tesla_rules(mode):
    hourly = {h: (-2.0 if h == 3 else 2.0 + h) for h in range(24)}
    plan = tariff.build_tariff(hourly, retail_adder_cents=8.0, sell_mode=mode)
    tariff.validate(plan)
    buy = plan["energy_charges"]["Summer"]["rates"]
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    assert len(buy) == 24
    assert buy["HOUR_05"] == pytest.approx(0.15)
    assert buy["HOUR_03"] == pytest.approx(0.06)
    expected_sell = {"supply": 0.07, "retail": 0.15, "zero": 0.0}[mode]
    assert sell["HOUR_05"] == pytest.approx(expected_sell)
    assert sell["HOUR_03"] >= 0


def test_sell_adder_raises_the_supply_credit():
    hourly = {h: 3.0 for h in range(24)}
    plan = tariff.build_tariff(hourly, retail_adder_cents=6.0, sell_mode="supply", sell_adder_cents=2.5)
    tariff.validate(plan)
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    assert sell["HOUR_05"] == pytest.approx(0.055)


def test_sell_adder_never_lifts_sell_above_buy():
    hourly = {h: 3.0 for h in range(24)}
    plan = tariff.build_tariff(hourly, retail_adder_cents=1.0, sell_mode="supply", sell_adder_cents=5.0)
    buy = plan["energy_charges"]["Summer"]["rates"]
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    assert sell["HOUR_05"] == pytest.approx(buy["HOUR_05"])


def test_supply_adjustment_moves_buy_and_sell_together():
    hourly = {h: 3.0 for h in range(24)}
    plan = tariff.build_tariff(
        hourly, retail_adder_cents=6.0, sell_mode="supply", sell_adder_cents=1.3, supply_adjustment_cents=1.2
    )
    tariff.validate(plan)
    buy = plan["energy_charges"]["Summer"]["rates"]
    sell = plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    assert buy["HOUR_05"] == pytest.approx(0.102)
    assert sell["HOUR_05"] == pytest.approx(0.055)


def test_negative_supply_adjustment_lowers_both_prices():
    hourly = {h: 3.0 for h in range(24)}
    plan = tariff.build_tariff(
        hourly, retail_adder_cents=6.0, sell_mode="supply", sell_adder_cents=1.3, supply_adjustment_cents=-0.4
    )
    assert plan["energy_charges"]["Summer"]["rates"]["HOUR_05"] == pytest.approx(0.086)
    assert plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]["HOUR_05"] == pytest.approx(0.039)


@pytest.mark.parametrize("mode", ["retail", "zero"])
def test_sell_adder_applies_only_to_supply_mode(mode):
    hourly = {h: 3.0 for h in range(24)}
    plain = tariff.build_tariff(hourly, retail_adder_cents=6.0, sell_mode=mode)
    added = tariff.build_tariff(hourly, retail_adder_cents=6.0, sell_mode=mode, sell_adder_cents=2.5)
    assert plain["sell_tariff"] == added["sell_tariff"]


def test_plan_periods_cover_the_day_once():
    plan = tariff.build_tariff({h: 3.0 for h in range(24)}, retail_adder_cents=0, sell_mode="supply")
    periods = plan["seasons"]["Summer"]["tou_periods"]
    last = periods["HOUR_23"]["periods"][0]
    assert (last["fromHour"], last["toHour"]) == (23, 0)
    assert all(p["periods"][0]["fromDayOfWeek"] == 0 and p["periods"][0]["toDayOfWeek"] == 6 for p in periods.values())



def test_rolling_hours_leaves_out_an_unpublished_hour():
    today = {h: 1.0 for h in range(23)}
    now = datetime(2026, 12, 9, 10, 44, tzinfo=CHICAGO)
    hours = tariff.rolling_hours(now, today, None)
    assert 23 not in hours and len(hours) == 23


def test_plan_without_the_last_hour_extends_the_hour_before():
    hourly = {h: 2.0 + h for h in range(23)}
    plan = tariff.build_tariff(hourly, retail_adder_cents=6.0, sell_mode="supply")
    tariff.validate(plan)
    periods = plan["seasons"]["Summer"]["tou_periods"]
    assert "HOUR_23" not in periods
    last = periods["HOUR_22"]["periods"][0]
    assert (last["fromHour"], last["toHour"]) == (22, 0)
    sell = plan["sell_tariff"]["seasons"]["Summer"]["tou_periods"]
    assert sell["HOUR_22"]["periods"][0]["toHour"] == 0

def test_validate_catches_a_gap():
    plan = tariff.build_tariff({h: 3.0 for h in range(24)}, retail_adder_cents=0, sell_mode="supply")
    del plan["seasons"]["Summer"]["tou_periods"]["HOUR_04"]
    del plan["energy_charges"]["Summer"]["rates"]["HOUR_04"]
    with pytest.raises(ValueError):
        tariff.validate(plan)


# Service

def test_sync_pushes_once_then_skips_an_unchanged_plan(tmp_path):
    cfg = make_config(tmp_path)
    day = date(2026, 12, 8)
    source = FakeSource({day: hourly_points(day, [2.0 + h for h in range(24)])})
    client = FakeClient()
    now = datetime(2026, 12, 8, 10, 2, tzinfo=CHICAGO)

    first = sync_once(cfg, push=True, now=now, source=source, client=client)
    second = sync_once(cfg, push=True, now=now, source=source, client=client)
    forced = sync_once(cfg, push=True, force=True, now=now, source=source, client=client)

    assert first.pushed and not second.pushed and second.unchanged and forced.pushed
    assert len(client.sent) == 2 and client.sent[0][0] == 42
    # Today's prices come from the cache after the first fetch, and every sync asks for tomorrow's prices.
    assert source.calls == 4


def test_sync_dry_run_sends_nothing(tmp_path):
    cfg = make_config(tmp_path)
    day = date(2026, 12, 8)
    source = FakeSource({day: hourly_points(day, [3.0] * 24)})
    client = FakeClient()
    result = sync_once(cfg, push=False, now=datetime(2026, 12, 8, 10, tzinfo=CHICAGO), source=source, client=client)
    assert not result.pushed and client.sent == []


def test_sync_fails_without_todays_prices(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(RuntimeError):
        sync_once(cfg, push=True, now=datetime(2026, 12, 8, 10, tzinfo=CHICAGO), source=FakeSource({}), client=FakeClient())


# Tesla tokens

def test_refresh_saves_the_rotated_token_before_use(tmp_path, monkeypatch):
    store = TokenStore(tmp_path / "tokens.json")
    store.save({"access_token": "old", "refresh_token": "r1", "expires_at": 0})
    calls = []

    def fake_request_json(method, url, **kwargs):
        calls.append(kwargs.get("form", {}))
        return {"access_token": "new", "refresh_token": "r2", "expires_in": 28800}

    monkeypatch.setattr("sunshinezone.tesla.http.request_json", fake_request_json)
    client = FleetClient("id", "secret", "na", store)
    assert client.access_token() == "new"
    assert calls[0]["grant_type"] == "refresh_token" and calls[0]["refresh_token"] == "r1"
    saved = json.loads((tmp_path / "tokens.json").read_text())
    assert saved["refresh_token"] == "r2"
    assert (tmp_path / "tokens.json").stat().st_mode & 0o777 == 0o600


# Scheduler

def test_next_wake_runs_hourly_and_retries_while_tomorrow_is_due(tmp_path):
    from sunshinezone.cli import next_wake

    cfg = make_config(tmp_path)
    morning = datetime(2026, 12, 8, 9, 2, 30, tzinfo=CHICAGO)
    assert next_wake(cfg, morning, has_tomorrow=False, failed=False) == datetime(2026, 12, 8, 10, 2, tzinfo=CHICAGO)
    afternoon = datetime(2026, 12, 8, 14, 2, tzinfo=CHICAGO)
    assert next_wake(cfg, afternoon, has_tomorrow=False, failed=False) == afternoon + timedelta(minutes=15)
    assert next_wake(cfg, afternoon, has_tomorrow=True, failed=False) == datetime(2026, 12, 8, 15, 2, tzinfo=CHICAGO)
    early = datetime(2026, 12, 8, 9, 0, 10, tzinfo=CHICAGO)
    assert next_wake(cfg, early, has_tomorrow=True, failed=True) == datetime(2026, 12, 8, 9, 2, tzinfo=CHICAGO)


def test_config_reads_the_sell_adder(tmp_path):
    from sunshinezone import config

    path = tmp_path / "config.toml"
    path.write_text('[prices]\nsource = "comed"\nsell_adder_cents = 2.5\n')
    assert config.load(str(path)).sell_adder_cents == pytest.approx(2.5)
    path.write_text('[prices]\nsource = "comed"\n')
    assert config.load(str(path)).sell_adder_cents == 0.0


def test_config_reads_the_supply_adjustment(tmp_path):
    from sunshinezone import config

    path = tmp_path / "config.toml"
    path.write_text('[prices]\nsource = "comed"\nsupply_adjustment_cents = -0.37\n')
    assert config.load(str(path)).supply_adjustment_cents == pytest.approx(-0.37)
    path.write_text('[prices]\nsource = "comed"\n')
    assert config.load(str(path)).supply_adjustment_cents == 0.0


# Backups

def test_first_push_saves_one_backup_and_later_pushes_save_none(tmp_path):
    from sunshinezone.service import list_backups

    cfg = make_config(tmp_path)
    day = date(2026, 12, 8)
    source = FakeSource({day: hourly_points(day, [3.0] * 24)})
    client = FakeClient()
    for force in (False, True):
        sync_once(cfg, push=True, force=force, now=datetime(2026, 12, 8, 10, tzinfo=CHICAGO), source=source, client=client)
    backups = list_backups(cfg)
    assert len(client.sent) == 2 and client.reads == 1
    assert len(backups) == 1 and backups[0].name.startswith("tariff-before-first-push-")
    assert json.loads(backups[0].read_text()) == {"response": OLD_PLAN}


def test_restore_sends_the_saved_plan_and_lets_the_next_push_through(tmp_path):
    from sunshinezone.service import list_backups, restore_backup

    cfg = make_config(tmp_path)
    day = date(2026, 12, 8)
    source = FakeSource({day: hourly_points(day, [3.0] * 24)})
    client = FakeClient()
    now = datetime(2026, 12, 8, 10, tzinfo=CHICAGO)
    sync_once(cfg, push=True, now=now, source=source, client=client)

    restore_backup(cfg, client, 42, list_backups(cfg)[0])
    assert client.sent[-1] == (42, OLD_PLAN)
    again = sync_once(cfg, push=True, now=now, source=source, client=client)
    assert again.pushed and len(client.sent) == 3


def test_backup_plan_rejects_a_file_without_a_plan():
    from sunshinezone.service import backup_plan

    assert backup_plan({"response": OLD_PLAN}) == OLD_PLAN
    assert backup_plan({"tariff_content_v2": OLD_PLAN}) == OLD_PLAN
    for bad in ({"response": {"code": "X"}}, [], {"response": None}):
        with pytest.raises(ValueError):
            backup_plan(bad)


# Domain check

# A P-256 public key made with openssl for these tests only.
P256_PEM = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE7lrIgmvcii83sHyWtD6pEgnst9ZD
9dUc6u/ilO1sc9VGtIbz1KMigSSL10FfogV4003VIGHJ33QyWpXQnwkHmA==
-----END PUBLIC KEY-----
"""
# A P-384 public key, which the Fleet API does not accept.
P384_PEM = """-----BEGIN PUBLIC KEY-----
MHYwEAYHKoZIzj0CAQYFK4EEACIDYgAE3GTxTWJKMJYVy5zVvl1onQPmUey85Rwr
A2TBrdkFY3QIQyKTkqKlJfVFUCBYVNMkrrhpA296YOeAW8t4gRQ2ads14a3aGwlP
NvKpHAlfGivdFnCJ2HVB2qdKkmozgFil
-----END PUBLIC KEY-----
"""


def serve(text):
    calls = []

    def fetch(method, url):
        calls.append(url)
        return text

    fetch.calls = calls
    return fetch


def test_check_domain_accepts_a_served_p256_key():
    from sunshinezone.domain import check_domain

    fetch = serve(P256_PEM)
    url, problems = check_domain("battery.example.org", P256_PEM, fetch=fetch)
    assert problems == []
    assert fetch.calls == ["https://battery.example.org/.well-known/appspecific/com.tesla.3p.public-key.pem"]


@pytest.mark.parametrize(
    "served, local, expected",
    [
        ("<html>not found</html>", None, "does not serve a PEM"),
        (P384_PEM, None, "P-256"),
        (P256_PEM, P384_PEM, "differs from the local"),
    ],
)
def test_check_domain_reports_a_bad_key(served, local, expected):
    from sunshinezone.domain import check_domain

    _, problems = check_domain("battery.example.org", local, fetch=serve(served))
    assert len(problems) == 1 and expected in problems[0]


@pytest.mark.parametrize("name", ["", "example.com", "https://battery.example.org", "mytesla.example.org"])
def test_check_domain_rejects_a_bad_name_before_fetching(name):
    from sunshinezone.domain import check_domain

    fetch = serve(P256_PEM)
    _, problems = check_domain(name, fetch=fetch)
    assert problems and fetch.calls == []


def test_check_domain_reports_a_fetch_failure():
    from sunshinezone.domain import check_domain

    def fetch(method, url):
        raise OSError("name does not resolve")

    _, problems = check_domain("battery.example.org", fetch=fetch)
    assert problems == ["could not fetch the key: name does not resolve"]


# Setup

def test_setup_stops_at_the_first_step_without_secrets(tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    from sunshinezone.cli import cmd_setup

    for name in ("TESLA_CLIENT_ID", "TESLA_CLIENT_SECRET", "PJM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"{name}_FILE", raising=False)

    def no_network(*args, **kwargs):
        raise AssertionError("setup reached the network")

    monkeypatch.setattr("sunshinezone.domain.http.request", no_network)
    cfg = make_config(tmp_path, tesla_domain="battery.example.org", tesla_redirect_uri="https://battery.example.org/callback")
    assert cmd_setup(cfg, Namespace(login=False, register=False)) == 2
    out = capsys.readouterr().out
    assert "set TESLA_CLIENT_ID in .env" in out and "set TESLA_CLIENT_SECRET in .env" in out
    assert "2/6" not in out


def test_sync_backfills_an_hour_once_the_source_publishes_it(tmp_path):
    cfg = make_config(tmp_path)
    day = date(2026, 12, 9)
    full = hourly_points(day, [float(h) for h in range(24)])
    source = FakeSource({day: full[:-1]})
    now = datetime(2026, 12, 9, 10, 44, tzinfo=CHICAGO)

    first = sync_once(cfg, push=False, now=now, source=source)
    assert "HOUR_23" not in first.plan["energy_charges"]["Summer"]["rates"]

    source.days[day] = full
    second = sync_once(cfg, push=False, now=now + timedelta(hours=2), source=source)
    assert second.hourly_cents[23] == 23.0
    assert not second.unchanged

    calls = source.calls
    sync_once(cfg, push=False, now=now + timedelta(hours=3), source=source)
    fetched_today = source.calls - calls
    assert fetched_today == 1  # only tomorrow is asked for, since today is complete


def test_sync_keeps_cached_hours_when_a_refetch_fails(tmp_path):
    cfg = make_config(tmp_path)
    day = date(2026, 12, 9)
    source = FakeSource({day: hourly_points(day, [3.0] * 23)})
    now = datetime(2026, 12, 9, 10, 44, tzinfo=CHICAGO)
    sync_once(cfg, push=False, now=now, source=source)

    def broken(d):
        if d == day:
            raise OSError("network down")
        return None

    source.fetch_day = broken
    result = sync_once(cfg, push=False, now=now + timedelta(hours=1), source=source)
    assert len(result.hourly_cents) == 23
