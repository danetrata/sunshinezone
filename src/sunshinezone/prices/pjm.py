"""Day-ahead hourly LMPs for one PJM pricing node from the PJM Data Miner 2 API.

PJM publishes the day-ahead market results in the early afternoon Eastern
time. PJM prices are in dollars per MWh, and the source returns cents per kWh.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import http
from . import PricePoint

BASE_URL = "https://api.pjm.com/api/v1/da_hrl_lmps"
EASTERN = ZoneInfo("America/New_York")


def parse_items(items: list[dict], pnode_id: int) -> list[PricePoint]:
    points = []
    for item in items:
        if int(item["pnode_id"]) != int(pnode_id):
            continue
        start = datetime.fromisoformat(item["datetime_beginning_utc"])
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        points.append(PricePoint(start=start, cents_per_kwh=float(item["total_lmp_da"]) / 10))
    return points


class PjmSource:
    name = "pjm"

    def __init__(self, api_key: str, pnode_id: int, tz: ZoneInfo, base_url: str = BASE_URL):
        if not api_key:
            raise ValueError("the PJM source needs an API key (PJM_API_KEY)")
        self.api_key = api_key
        self.pnode_id = pnode_id
        self.tz = tz
        self.base_url = base_url

    def fetch_day(self, day: date) -> list[PricePoint] | None:
        start = datetime(day.year, day.month, day.day, tzinfo=self.tz).astimezone(timezone.utc)
        nxt = day + timedelta(days=1)
        end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=self.tz).astimezone(timezone.utc)
        # The PJM date filter includes its end, so the window stops a minute early.
        last = end - timedelta(minutes=1)
        window = f"{start:%m/%d/%Y %H:%M}to{last:%m/%d/%Y %H:%M}"
        data = http.request_json(
            "GET",
            self.base_url,
            params={
                "datetime_beginning_utc": window,
                "pnode_id": str(self.pnode_id),
                "row_is_current": "TRUE",
                "fields": "datetime_beginning_utc,pnode_id,total_lmp_da",
                "startRow": "1",
                "rowCount": "100",
            },
            headers={"Ocp-Apim-Subscription-Key": self.api_key},
        )
        points = parse_items((data or {}).get("items", []), self.pnode_id)
        return points or None
