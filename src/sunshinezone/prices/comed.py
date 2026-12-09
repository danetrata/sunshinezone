"""ComEd day-ahead prices from the feed behind the ComEd Hourly Pricing website.

ComEd documents only real-time feeds. The day-ahead series comes from the
ServletFeed URLs that the public day-ahead page loads, so this source is
opt-in. ComEd publishes the next day's prices after 5 p.m. Central.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .. import http
from . import PricePoint

BASE_URL = "https://hourlypricing.comed.com/rrtp/ServletFeed"
COMED_TZ = ZoneInfo("America/Chicago")

# The feed labels its points Date.UTC, but the values are Central wall-clock
# hours with a zero-based month, as the site's own price table shows.
_POINT = re.compile(
    r"Date\.UTC\(\s*(\d{4})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*,\s*\d{1,2}\s*\)\s*,\s*(-?\d+(?:\.\d+)?)"
)


def parse_series(text: str) -> list[PricePoint]:
    points = []
    for y, mo, d, h, mi, price in _POINT.findall(text):
        start = datetime(int(y), int(mo) + 1, int(d), int(h), int(mi), tzinfo=COMED_TZ)
        points.append(PricePoint(start=start, cents_per_kwh=float(price)))
    return points


class ComEdSource:
    name = "comed"

    def __init__(self, base_url: str = BASE_URL):
        self.base_url = base_url

    def _feed(self, feed_type: str) -> str:
        return http.request("GET", self.base_url, params={"type": feed_type})

    def fetch_day(self, day: date) -> list[PricePoint] | None:
        today = datetime.now(COMED_TZ).date()
        if day == today:
            feed = "daynexttoday"
        elif (day - today).days == 1:
            if "true" not in self._feed("hasdaynexttomorrow").lower():
                return None
            feed = "daynexttomorrow"
        else:
            raise ValueError(f"the ComEd feed serves only today and tomorrow, not {day}")
        points = [p for p in parse_series(self._feed(feed)) if p.start.date() == day]
        return points or None
