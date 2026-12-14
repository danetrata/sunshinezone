import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sunshinezone import conditions as c
from sunshinezone.config import load_conditions

FIXTURES = Path(__file__).parent / "fixtures"
CHICAGO = ZoneInfo("America/Chicago")
REPORTS = json.loads((FIXTURES / "metar_chicago_2026-12-14.json").read_text())
NEARBY = [("KMDW", "Midway"), ("KMKE", "Milwaukee"), ("KXXX", "Nowhere"), ("KGYY", "Gary")]


def test_current_conditions_read_the_newest_ohare_report():
    now = c.current(REPORTS, "KORD")
    assert now["time"] == "2026-12-14T17:00:00.000Z"
    assert now["weather"] == "Light Snow"
    assert (now["temp_f"], now["dewpoint_f"], now["humidity"]) == (32, 29, 88)
    # Wind chill at 32 F and 13 mph.
    assert now["feels_f"] == 22
    assert now["wind"] == "E 13"
    assert (now["visibility_mi"], now["ceiling_ft"]) == ("1.25", 2200)
    assert now["pressure_inhg"] == 29.89


def test_current_conditions_need_a_report_from_the_station():
    assert c.current(REPORTS, "KXXX") is None


def test_pressure_trend_compares_with_a_report_three_hours_older():
    base = {"icaoId": "KAAA", "temp": 0, "dewp": -2, "wdir": 90, "wspd": 5, "visib": 10, "altim": 1013.0}
    older = dict(base, obsTime=0, altim=1016.0)
    newer = dict(base, obsTime=10800)
    assert c.current([newer, older], "KAAA")["pressure_trend"] == "falling"
    assert c.current([newer, dict(older, altim=1013.2)], "KAAA")["pressure_trend"] == "steady"
    assert c.current([newer, dict(older, obsTime=7200)], "KAAA")["pressure_trend"] == ""


def test_observations_keep_the_configured_order_and_skip_a_silent_station():
    rows = c.observations(REPORTS, NEARBY)
    assert [r["name"] for r in rows] == ["Midway", "Milwaukee", "Gary"]
    assert rows[0] == {"name": "Midway", "temp_f": 33, "weather": "Light Snow", "wind": "NNE 13"}


@pytest.mark.parametrize(
    "wx, cover, words",
    [
        ("-SN BR", "OVC", "Light Snow"),
        ("+SHSN", "OVC", "Heavy Snow Showers"),
        ("FZRA", "OVC", "Freezing Rain"),
        ("TSRA", "BKN", "Thunderstorm"),
        ("BR", "OVC", "Mist"),
        (None, "SCT", "Partly Cloudy"),
        (None, "CLR", "Clear"),
        (None, None, ""),
    ],
)
def test_weather_words(wx, cover, words):
    assert c.weather_words(wx, cover) == words


def test_wind_chill_applies_only_when_cold_and_windy():
    assert c.wind_chill(32, 13) == 22
    assert c.wind_chill(60, 20) == 60
    assert c.wind_chill(20, 2) == 20


def test_ceiling_is_the_lowest_broken_or_overcast_base():
    clouds = [{"cover": "SCT", "base": 800}, {"cover": "BKN", "base": 3000}, {"cover": "OVC", "base": 9000}]
    assert c.ceiling(clouds) == 3000
    assert c.ceiling([{"cover": "FEW", "base": 5000}]) is None


@pytest.mark.parametrize(
    "after, expected",
    [
        # The four phases after 14 Dec 2026, as weather.com RetroCast showed them that day.
        ("2026-12-14T17:00:00+00:00", [("First", "2026-12-16"), ("Full", "2026-12-23"), ("Last", "2026-12-30"), ("New", "2027-01-07")]),
        # The April 2024 phases from the US Naval Observatory, in Chicago time.
        ("2024-04-01T00:00:00+00:00", [("Last", "2024-04-01"), ("New", "2024-04-08"), ("First", "2024-04-15"), ("Full", "2024-04-23")]),
    ],
)
def test_moon_phases(after, expected):
    phases = c.moon_phases(datetime.fromisoformat(after), CHICAGO)
    assert [(p["phase"], p["date"]) for p in phases] == expected


def test_forecast_text_looks_up_the_forecast_address_once(monkeypatch):
    forecast = json.loads((FIXTURES / "nws_forecast_chicago_2026-12-14.json").read_text())
    calls = []

    def fake(method, url, **kwargs):
        calls.append(url)
        if "/points/" in url:
            return {"properties": {"forecast": "https://example.test/forecast"}}
        return forecast

    monkeypatch.setattr(c.http, "request_json", fake)
    cache = {}
    first = c.forecast_text(41.88, -87.63, cache)
    c.forecast_text(41.88, -87.63, cache)
    assert [p["name"] for p in first] == ["Today", "Tonight", "Tuesday", "Tuesday Night"]
    assert first[0]["text"].startswith(forecast["properties"]["periods"][0]["detailedForecast"][:20])
    assert sum("/points/" in u for u in calls) == 1 and len(calls) == 3


def test_build_leaves_out_a_failed_source(monkeypatch):
    def fake(method, url, **kwargs):
        if "aviationweather" in url:
            return REPORTS
        if "open-meteo" in url:
            return {"daily": {"time": ["2026-12-14"], "sunrise": ["2026-12-14T07:15"], "sunset": ["2026-12-14T16:22"]}}
        raise TimeoutError("read timed out")

    monkeypatch.setattr(c.http, "request_json", fake)
    now = datetime(2026, 12, 14, 11, 2, tzinfo=CHICAGO)
    feed = c.build(41.88, -87.63, CHICAGO, "KORD", NEARBY, now, {})
    assert set(feed) == {"updated", "current", "observations", "almanac"}
    assert feed["almanac"]["sun"][0] == {"date": "2026-12-14", "sunrise": "2026-12-14T07:15", "sunset": "2026-12-14T16:22"}
    assert len(feed["almanac"]["moon"]) == 4


def test_config_reads_the_nearby_pairs():
    cfg = load_conditions({"station": "kord", "nearby": [["kmdw", "Midway"]]})
    assert cfg.station == "KORD" and cfg.nearby == [("KMDW", "Midway")]
    with pytest.raises(ValueError):
        load_conditions({"nearby": ["KMDW"]})
    with pytest.raises(ValueError):
        load_conditions({"stations": "KORD"})


def test_hourly_publish_writes_the_conditions_file(tmp_path, monkeypatch):
    from sunshinezone import cli, config

    path = tmp_path / "config.toml"
    path.write_text(
        'timezone = "America/Chicago"\n[reserve]\nlatitude = 41.88\nlongitude = -87.63\n'
        '[status]\npublish_battery = true\n[conditions]\nstation = "kmdw"\nnearby = [["KMKE", "Milwaukee"]]\n'
    )
    cfg = config.load(str(path))
    written, calls = {}, []

    def fake_build(*args):
        calls.append(args)
        return {"updated": "now", "current": {"temp_f": 30}}

    def no_battery(cfg):
        raise RuntimeError("no Tesla in this test")

    monkeypatch.setattr(cli, "battery_status", no_battery)
    monkeypatch.setattr(cli.conditions_mod, "build", fake_build)
    monkeypatch.setattr(cli, "write_public", lambda cfg, name, data: written.__setitem__(name, data))
    cli.publish_step(cfg, datetime(2026, 12, 14, 11, tzinfo=CHICAGO), None, None)
    assert written == {"conditions.json": {"updated": "now", "current": {"temp_f": 30}}}
    assert calls[0][3:5] == ("KMDW", [("KMKE", "Milwaukee")])

    cfg.publish_battery = False
    written.clear()
    cli.publish_step(cfg, datetime(2026, 12, 14, 11, tzinfo=CHICAGO), None, None)
    assert written == {}
