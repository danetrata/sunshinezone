"""Command-line entry point."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta

from pathlib import Path

from . import conditions as conditions_mod
from . import config as config_mod
from . import domain as domain_mod
from .config import secret
from .http import HttpError
from .prices import IncompletePrices, normalize_day
from .service import (
    battery_status,
    forecast_feed,
    graphs_feed,
    publish_graphs,
    price_feed,
    publish_battery,
    write_public,
    day_prices,
    list_backups,
    make_client,
    make_source,
    only_site_id,
    reserve_once,
    restore_backup,
    save_backup,
    State,
    sync_once,
)
from .tesla import NotLoggedIn
from .tariff import period_label

log = logging.getLogger("sunshinezone")
# The Weather Service forecast address for the location, looked up once per run.
NWS_CACHE: dict = {}
# Tomorrow's prices are expected from this local hour on, so the loop retries sooner.
TOMORROW_EXPECTED_HOUR = 13


def cmd_prices(cfg, args) -> int:
    source = make_source(cfg, args.source)
    now = datetime.now(cfg.timezone)
    day = now.date() + timedelta(days=1 if args.tomorrow else 0)
    state = State(cfg.data_dir / "state.json")
    hours = day_prices(source, state, day, cfg)
    if hours is None:
        print(f"{source.name} has not published prices for {day}")
        return 1
    print(f"{source.name} day-ahead prices for {day} (cents per kWh, supply only)")
    for h in range(24):
        print(f"  {h:02d}:00  {fmt(hours.get(h), 6)}")
    return 0


def fmt(value: float | None, width: int) -> str:
    return f"{value:{width}.2f}" if value is not None else "-".rjust(width)


def cmd_compare(cfg, args) -> int:
    now = datetime.now(cfg.timezone)
    day = now.date() + timedelta(days=1 if args.tomorrow else 0)
    columns = {}
    for name in ("comed", "pjm"):
        try:
            source = make_source(cfg, name)
        except ValueError as exc:
            print(f"skipping {name}: {exc}")
            continue
        points = source.fetch_day(day)
        if points:
            columns[name] = normalize_day(points, day, cfg.timezone, allow_trailing_gap=True)
    print(f"day-ahead prices for {day} (cents per kWh)")
    print("  hour   " + "  ".join(f"{n:>7}" for n in columns))
    for h in range(24):
        print(f"  {h:02d}:00  " + "  ".join(fmt(columns[n].get(h), 7) for n in columns))
    return 0


def print_plan(result) -> None:
    buy = result.plan["energy_charges"]["Summer"]["rates"]
    sell = result.plan["sell_tariff"]["energy_charges"]["Summer"]["rates"]
    print(f"plan built at {result.now:%Y-%m-%d %H:%M %Z}; tomorrow's prices known: {result.has_tomorrow}")
    print("  hour   supply ¢   buy $/kWh   sell $/kWh")
    for h in range(24):
        mark = "  <- now" if h == result.now.hour else ""
        label = period_label(h)
        if label not in buy:
            print(f"  {h:02d}:00  {fmt(None, 8)}   not published, so the hour before covers it{mark}")
            continue
        print(f"  {h:02d}:00  {result.hourly_cents[h]:8.2f}   {buy[label]:9.5f}   {sell[label]:10.5f}{mark}")


def cmd_plan(cfg, args) -> int:
    result = sync_once(cfg, push=False)
    if args.json:
        json.dump(result.plan, sys.stdout, indent=2)
        print()
    else:
        print_plan(result)
        print("dry run: nothing was sent to Tesla")
    return 0


def cmd_push(cfg, args) -> int:
    result = sync_once(cfg, push=True, force=args.force)
    print_plan(result)
    print("sent to Tesla" if result.pushed else "unchanged since the last push, so nothing was sent")
    return 0


def next_wake(cfg, now: datetime, has_tomorrow: bool, failed: bool) -> datetime:
    wake = (now + timedelta(hours=1)).replace(minute=cfg.run_minute, second=0, microsecond=0)
    if now.minute < cfg.run_minute:
        wake = now.replace(minute=cfg.run_minute, second=0, microsecond=0)
    if failed or (not has_tomorrow and now.hour >= TOMORROW_EXPECTED_HOUR):
        wake = min(wake, now + timedelta(minutes=cfg.retry_minutes))
    return wake


def cmd_run(cfg, args) -> int:
    log.info(
        "starting: source=%s sell_mode=%s adder=%.3f cents sell_adder=%.3f cents adjustment=%.3f cents",
        cfg.source,
        cfg.sell_mode,
        cfg.retail_adder_cents,
        cfg.sell_adder_cents,
        cfg.supply_adjustment_cents,
    )
    if cfg.reserve.enabled:
        log.info("weather reserve is on: %s", cfg.reserve.rules)
    while True:
        now = datetime.now(cfg.timezone)
        has_tomorrow, failed, result = False, False, None
        try:
            result = sync_once(cfg, push=True, now=now)
            has_tomorrow = result.has_tomorrow
        except Exception:
            failed = True
            log.exception("sync failed")
        reserve_result = reserve_step(cfg, now)
        publish_step(cfg, now, result, reserve_result)
        wake = next_wake(cfg, now, has_tomorrow, failed)
        log.info("next sync at %s", wake.isoformat(timespec="minutes"))
        time.sleep(max(1.0, (wake - datetime.now(cfg.timezone)).total_seconds()))


def print_reserve(result) -> None:
    print("  day          daylight cloud   daylight rain mm   snow cm   sun MJ/m2   sun % of clear   outlook")
    for day, kind in result.decision.days:
        cloud = f"{day.cloud_pct:5.0f}%" if day.cloud_pct is not None else "     -"
        sun = f"{day.radiation_mj:9.2f}" if day.radiation_mj is not None else "        -"
        ratio = f"{day.sun_pct:13.0f}%" if day.sun_pct is not None else "             -"
        print(f"  {day.day:%a %d %b}   {cloud:>14}   {day.rain_mm:16.1f}   {day.snow_cm:7.1f}   {sun}   {ratio}   {kind}")
    print(f"reserve: {result.decision.percent}% because {result.decision.reason}")
    if result.current is not None:
        print(f"Tesla holds {result.current}%")
    print(result.note)


def cmd_reserve(cfg, args) -> int:
    print_reserve(reserve_once(cfg, push=args.push))
    return 0


def reserve_step(cfg, now: datetime):
    if not cfg.reserve.enabled:
        return None
    try:
        result = reserve_once(cfg, push=True, now=now)
        log.info("reserve: %s%% because %s; %s", result.decision.percent, result.decision.reason, result.note)
        return result
    except Exception:
        log.exception("reserve check failed, so the reserve stays as it is")
        return None


def publish_step(cfg, now: datetime, sync_result, reserve_result) -> None:
    if cfg.publish_battery:
        publish_page_feeds(cfg, now, sync_result, reserve_result)
    if cfg.publish_graphs:
        try:
            log.info("graphs: %s", publish_graphs(cfg, now))
        except Exception:
            log.exception("writing the graphs file failed, so the page keeps the last file")


def publish_page_feeds(cfg, now: datetime, sync_result, reserve_result) -> None:
    try:
        status = battery_status(cfg)
        publish_battery(cfg, status)
        log.info("battery: %s%% charged, reserve %s%%, grid %s W", status["percent"], status["reserve"], status["grid_w"])
    except Exception:
        log.exception("battery reading failed, so the page keeps the last reading")
    try:
        if sync_result is not None:
            write_public(cfg, "prices.json", price_feed(sync_result))
        if reserve_result is not None:
            write_public(cfg, "forecast.json", forecast_feed(reserve_result, now))
    except Exception:
        log.exception("writing the price or forecast file failed")
    if cfg.conditions.station and cfg.reserve.latitude is not None and cfg.reserve.longitude is not None:
        try:
            feed = conditions_mod.build(
                cfg.reserve.latitude, cfg.reserve.longitude, cfg.timezone,
                cfg.conditions.station, cfg.conditions.nearby, now, NWS_CACHE,
            )
            write_public(cfg, "conditions.json", feed)
            log.info("conditions: wrote %s", ", ".join(k for k in feed if k != "updated") or "nothing")
        except Exception:
            log.exception("writing the conditions file failed")


def cmd_conditions(cfg, args) -> int:
    if not cfg.conditions.station or cfg.reserve.latitude is None or cfg.reserve.longitude is None:
        print("set conditions.station, reserve.latitude, and reserve.longitude in the config first", file=sys.stderr)
        return 2
    now = datetime.now(cfg.timezone)
    feed = conditions_mod.build(
        cfg.reserve.latitude, cfg.reserve.longitude, cfg.timezone, cfg.conditions.station, cfg.conditions.nearby, now, NWS_CACHE
    )
    print(json.dumps(feed, indent=2))
    return 0


def cmd_graphs(cfg, args) -> int:
    now = datetime.now(cfg.timezone)
    day = args.day or now.date() - timedelta(days=1)
    # graphs_feed never saves the price cache, so the command writes nothing.
    feed, _ = graphs_feed(cfg, day, now)
    print(json.dumps(feed, indent=2))
    return 0


def cmd_battery(cfg, args) -> int:
    status = battery_status(cfg)
    print(json.dumps(status, indent=2))
    if args.publish:
        print("written to", publish_battery(cfg, status))
    return 0


def cmd_login(cfg, args) -> int:
    if not cfg.tesla_redirect_uri:
        print("set tesla.redirect_uri in the config first", file=sys.stderr)
        return 2
    client = make_client(cfg)
    url, state = client.authorize_url(cfg.tesla_redirect_uri)
    print("1. Open this URL in a browser and sign in to Tesla:\n")
    print(f"   {url}\n")
    print("2. Tesla sends the browser to your redirect URI. Copy the full address")
    print("   from the address bar, even when the page shows an error, and paste it here.\n")
    pasted = input("redirect URL: ").strip()
    query = urllib.parse.parse_qs(urllib.parse.urlparse(pasted).query)
    if query.get("state", [""])[0] != state:
        print("the state value does not match this login attempt; start again", file=sys.stderr)
        return 1
    code = query.get("code", [""])[0]
    if not code:
        print("the pasted URL has no code parameter", file=sys.stderr)
        return 1
    client.exchange_code(code, cfg.tesla_redirect_uri)
    print("signed in; tokens saved to", client.store.path)
    return 0


def cmd_register(cfg, args) -> int:
    if not cfg.tesla_domain:
        print("set tesla.domain in the config first", file=sys.stderr)
        return 2
    print(json.dumps(make_client(cfg).register_partner(cfg.tesla_domain), indent=2))
    return 0


def cmd_sites(cfg, args) -> int:
    for site in make_client(cfg).energy_sites():
        print(site.get("energy_site_id"), site.get("site_name", ""), site.get("resource_type", ""))
    return 0


def cmd_check_domain(cfg, args) -> int:
    local = Path(args.key).read_text() if args.key else None
    url, problems = domain_mod.check_domain(cfg.tesla_domain, local)
    for problem in problems:
        print(f"problem: {problem}")
    if problems:
        print(f"the Fleet API reads the key from {url}")
        return 1
    print(f"ok: {url} serves a P-256 public key" + (" that matches the local key" if local else ""))
    return 0


def site_id_for(cfg, client) -> int:
    return cfg.energy_site_id if cfg.energy_site_id is not None else only_site_id(client)


def cmd_backup(cfg, args) -> int:
    client = make_client(cfg)
    path = save_backup(cfg, client, site_id_for(cfg, client))
    print("saved the current rate plan to", path)
    return 0


def cmd_restore(cfg, args) -> int:
    if not args.file:
        backups = list_backups(cfg)
        print("saved rate plans:" if backups else f"no saved rate plans in {cfg.data_dir / 'backups'}")
        for path in backups:
            print(" ", path)
        return 0
    client = make_client(cfg)
    plan = restore_backup(cfg, client, site_id_for(cfg, client), Path(args.file))
    print(f"sent the saved plan {plan.get('code', '')} {plan.get('name', '')} to Tesla")
    print("a running sunshinezone container replaces this plan at its next sync, so stop the container to keep it")
    return 0


def setup_problems(cfg) -> list[str]:
    problems = domain_mod.domain_problems(cfg.tesla_domain)
    if not cfg.tesla_redirect_uri.startswith("https://"):
        problems.append("set tesla.redirect_uri to the https address registered on the Tesla app")
    for name in ("TESLA_CLIENT_ID", "TESLA_CLIENT_SECRET"):
        if not secret(name):
            problems.append(f"set {name} in .env")
    if cfg.source == "pjm" and not secret("PJM_API_KEY"):
        problems.append('set PJM_API_KEY in .env, or set prices.source = "comed"')
    return problems


def cmd_setup(cfg, args) -> int:
    print("== 1/6 Check the config and secrets")
    problems = setup_problems(cfg)
    for problem in problems:
        print(f"problem: {problem}")
    if problems:
        return 2
    print("ok")

    print("\n== 2/6 Check that the domain serves the public key")
    if cmd_check_domain(cfg, argparse.Namespace(key=None)):
        return 1

    print("\n== 3/6 Register the domain with the Fleet API")
    client = make_client(cfg)
    state = State(cfg.data_dir / "state.json")
    wanted = {"domain": cfg.tesla_domain, "region": cfg.tesla_region}
    if state.data.get("registered") == wanted and not args.register:
        print(f"ok: {cfg.tesla_domain} was registered in region {cfg.tesla_region} before")
    else:
        client.register_partner(cfg.tesla_domain)
        state.data["registered"] = wanted
        state.save()
        print(f"ok: registered {cfg.tesla_domain} in region {cfg.tesla_region}")

    print("\n== 4/6 Sign in to Tesla")
    if client.store.load() and not args.login:
        print("ok: tokens are saved, so the sign-in is skipped (pass --login to sign in again)")
    else:
        code = cmd_login(cfg, args)
        if code:
            return code

    print("\n== 5/6 Find the energy site")
    sites = client.energy_sites()
    for site in sites:
        print(f"  {site.get('energy_site_id')}  {site.get('site_name', '')}")
    site_id = site_id_for(cfg, client)
    print(f"ok: using energy site {site_id}")

    print("\n== 6/6 Save the current rate plan and build a plan without sending it")
    print("saved the current rate plan to", save_backup(cfg, client, site_id))
    print_plan(sync_once(cfg, push=False))
    print("\nSetup is done and nothing was sent to Tesla. Next steps:")
    print("  1. Set the three per-kWh values under [prices] from your bill.")
    print("  2. Check the plan:        docker compose run --rm sunshinezone plan")
    print("  3. Send it once:          docker compose run --rm sunshinezone push")
    print("  4. Start the hourly sync: docker compose up -d")
    return 0


def cmd_tariff(cfg, args) -> int:
    client = make_client(cfg)
    print(json.dumps(client.get_tariff(site_id_for(cfg, client)), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sunshinezone")
    parser.add_argument("--config", help="path to config.toml (default: $SUNSHINEZONE_CONFIG or /config/config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("prices", help="print one day of day-ahead prices")
    p.add_argument("--source", choices=["pjm", "comed"])
    p.add_argument("--tomorrow", action="store_true")
    p.set_defaults(func=cmd_prices)

    p = sub.add_parser("compare", help="print ComEd and PJM day-ahead prices side by side")
    p.add_argument("--tomorrow", action="store_true")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("plan", help="build the rate plan without sending it")
    p.add_argument("--json", action="store_true", help="print the tariff_content_v2 JSON")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("push", help="build the rate plan and send it to Tesla once")
    p.add_argument("--force", action="store_true", help="send even when the plan matches the last push")
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("reserve", help="choose the backup reserve from the weather forecast")
    p.add_argument("--push", action="store_true", help="send the reserve to Tesla; without it nothing is sent")
    p.set_defaults(func=cmd_reserve)

    p = sub.add_parser("battery", help="print the Powerwall charge and reserve")
    p.add_argument("--publish", action="store_true", help="also write data/public/battery.json for the web page")
    p.set_defaults(func=cmd_battery)

    p = sub.add_parser("graphs", help="print the graphs file for one day without writing it")
    p.add_argument("--day", type=date.fromisoformat, help="the local day as YYYY-MM-DD, yesterday by default")
    p.set_defaults(func=cmd_graphs)

    sub.add_parser("conditions", help="print the conditions file the web page reads").set_defaults(func=cmd_conditions)
    sub.add_parser("run", help="sync every hour until stopped").set_defaults(func=cmd_run)
    sub.add_parser("login", help="sign in to Tesla once and save the tokens").set_defaults(func=cmd_login)
    sub.add_parser("register", help="register the app domain with the Fleet API region").set_defaults(func=cmd_register)
    sub.add_parser("sites", help="list the energy sites on the Tesla account").set_defaults(func=cmd_sites)
    sub.add_parser("tariff", help="print the rate plan Tesla holds for the site").set_defaults(func=cmd_tariff)

    p = sub.add_parser("check-domain", help="check that tesla.domain serves the app's public key")
    p.add_argument("--key", help="a local public-key.pem the served key must match")
    p.set_defaults(func=cmd_check_domain)

    sub.add_parser("backup", help="save the rate plan Tesla holds into /data/backups").set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="send a saved rate plan back to Tesla, or list the saved plans")
    p.add_argument("file", nargs="?", help="a file from /data/backups; leave it out to list the files")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("setup", help="check, register, sign in, and save the current plan, step by step")
    p.add_argument("--login", action="store_true", help="sign in again even when tokens are saved")
    p.add_argument("--register", action="store_true", help="register the domain again")
    p.set_defaults(func=cmd_setup)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = config_mod.load(args.config)
        return args.func(cfg, args)
    except (ValueError, RuntimeError, NotLoggedIn, HttpError, IncompletePrices) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
