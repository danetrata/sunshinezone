"""ComEd day-ahead prices from the feed behind the ComEd Hourly Pricing website.

ComEd documents only real-time feeds. The day-ahead series comes from the
ServletFeed URLs that the public day-ahead page loads, so this source is
opt-in. ComEd publishes the next day's prices at about 4:30 p.m. Central.

ComEd labels each price with the end of its hour, so a day's feed runs from
11 p.m. the evening before to 11 p.m. The last hour of a local day arrives
with the next day's feed.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .. import http
from . import PricePoint

BASE_URL = "https://hourlypricing.comed.com/rrtp/ServletFeed"
COMED_TZ = ZoneInfo("America/Chicago")

# The feed labels its points Date.UTC, but the values are Central wall-clock
# hour endings with a zero-based month, as the site's own price table shows.
_POINT = re.compile(
    r"Date\.UTC\(\s*(\d{4})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,\s*\d{1,2}\s*\)\s*,\s*(-?\d+(?:\.\d+)?)"
)


def parse_series(text: str) -> list[PricePoint]:
    points = []
    for y, mo, d, h, mi, price in _POINT.findall(text):
        end = datetime(int(y), int(mo) + 1, int(d), int(h), int(mi), tzinfo=COMED_TZ)
        # Step back in UTC, so the hour before a DST change is one real hour.
        start = (end.astimezone(ZoneInfo("UTC")) - timedelta(hours=1)).astimezone(COMED_TZ)
        points.append(PricePoint(start=start, cents_per_kwh=float(price)))
    return points


class ComEdSource:
    name = "comed"

    def __init__(self, base_url: str = BASE_URL):
        self.base_url = base_url

    def _feed(self, feed_type: str) -> str:
        return http.request("GET", self.base_url, params={"type": feed_type})

    def _has_tomorrow(self) -> bool:
        return "true" in self._feed("hasdaynexttomorrow").lower()

    def fetch_day(self, day: date) -> list[PricePoint] | None:
        today = datetime.now(COMED_TZ).date()
        if day == today:
            feeds = ["daynexttoday"] + (["daynexttomorrow"] if self._has_tomorrow() else [])
        elif (day - today).days == 1:
            if not self._has_tomorrow():
                return None
            feeds = ["daynexttomorrow"]
        else:
            raise ValueError(f"the ComEd feed serves only today and tomorrow, not {day}")
        points = [p for f in feeds for p in parse_series(self._feed(f)) if p.start.date() == day]
        return points or None
