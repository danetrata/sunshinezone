"""Tesla Fleet API client for the energy-site calls this service needs."""

from __future__ import annotations

import json
import os
import secrets
import time
import urllib.parse
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import http

AUTHORIZE_URL = "https://auth.tesla.com/oauth2/v3/authorize"
TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
REGION_BASE_URLS = {
    "na": "https://fleet-api.prd.na.vn.cloud.tesla.com",
    "eu": "https://fleet-api.prd.eu.vn.cloud.tesla.com",
    "cn": "https://fleet-api.prd.cn.vn.cloud.tesla.cn",
}
SCOPES = "openid offline_access energy_device_data energy_cmds"
# A partner token belongs to the app and not to a signed-in account, so the refresh scope stays out.
PARTNER_SCOPES = "openid energy_device_data energy_cmds"
REFRESH_MARGIN_SECONDS = 300


class NotLoggedIn(Exception):
    pass


class TokenStore:
    """Keeps the Tesla tokens in one JSON file readable only by the service."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        return json.loads(self.path.read_text())

    def save(self, tokens: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(tokens, f)
        os.replace(tmp, self.path)


class FleetClient:
    def __init__(self, client_id: str, client_secret: str, region: str, store: TokenStore):
        if region not in REGION_BASE_URLS:
            raise ValueError(f"unknown Tesla region {region!r}")
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = REGION_BASE_URLS[region]
        self.store = store

    def authorize_url(self, redirect_uri: str) -> tuple[str, str]:
        state = secrets.token_urlsafe(16)
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": redirect_uri,
                "scope": SCOPES,
                "state": state,
                "prompt_missing_scopes": "true",
            }
        )
        return f"{AUTHORIZE_URL}?{query}", state

    def _save_token_response(self, resp: dict[str, Any]) -> dict[str, Any]:
        tokens = {
            "access_token": resp["access_token"],
            "refresh_token": resp["refresh_token"],
            "expires_at": int(time.time()) + int(resp.get("expires_in", 0)),
        }
        # Tesla refresh tokens are single use, so the new one is on disk before any use.
        self.store.save(tokens)
        return tokens

    def exchange_code(self, code: str, redirect_uri: str) -> None:
        resp = http.request_json(
            "POST",
            TOKEN_URL,
            form={
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "audience": self.base_url,
                "redirect_uri": redirect_uri,
            },
        )
        self._save_token_response(resp)

    def access_token(self) -> str:
        tokens = self.store.load()
        if not tokens:
            raise NotLoggedIn("no Tesla tokens saved; run the login command first")
        if tokens["expires_at"] - REFRESH_MARGIN_SECONDS > time.time():
            return tokens["access_token"]
        resp = http.request_json(
            "POST",
            TOKEN_URL,
            form={
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "refresh_token": tokens["refresh_token"],
            },
        )
        return self._save_token_response(resp)["access_token"]

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        return http.request_json(
            method,
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.access_token()}"},
            json_body=body,
        )

    def energy_sites(self) -> list[dict[str, Any]]:
        products = (self._call("GET", "/api/1/products") or {}).get("response", [])
        return [p for p in products if "energy_site_id" in p]

    def get_tariff(self, site_id: int) -> Any:
        return self._call("GET", f"/api/1/energy_sites/{site_id}/tariff_rate")

    def set_tariff(self, site_id: int, tariff: dict) -> Any:
        return self._call(
            "POST",
            f"/api/1/energy_sites/{site_id}/time_of_use_settings",
            {"tou_settings": {"tariff_content_v2": tariff}},
        )

    def site_info(self, site_id: int) -> dict[str, Any]:
        return (self._call("GET", f"/api/1/energy_sites/{site_id}/site_info") or {}).get("response", {})

    def live_status(self, site_id: int) -> dict[str, Any]:
        return (self._call("GET", f"/api/1/energy_sites/{site_id}/live_status") or {}).get("response", {})

    def power_history(self, site_id: int, time_zone: str) -> list[dict[str, Any]]:
        """Today's power readings in five-minute steps, with solar_power in watts."""
        path = f"/api/1/energy_sites/{site_id}/calendar_history?kind=power&period=day&time_zone={time_zone}"
        return ((self._call("GET", path) or {}).get("response") or {}).get("time_series") or []

    def _day_history(self, site_id: int, kind: str, time_zone: str, day: date) -> list[dict[str, Any]]:
        # Without end_date the call returns today, so end_date names the last second of the day asked for.
        end = datetime.combine(day, dt_time(23, 59, 59), ZoneInfo(time_zone))
        query = urllib.parse.urlencode(
            {"kind": kind, "period": "day", "time_zone": time_zone, "end_date": end.isoformat()}
        )
        path = f"/api/1/energy_sites/{site_id}/calendar_history?{query}"
        return ((self._call("GET", path) or {}).get("response") or {}).get("time_series") or []

    def energy_history(self, site_id: int, time_zone: str, day: date) -> list[dict[str, Any]]:
        """One day of energy flows in five-minute steps, each field in Wh, split by source and destination."""
        return self._day_history(site_id, "energy", time_zone, day)

    def soe_history(self, site_id: int, time_zone: str, day: date) -> list[dict[str, Any]]:
        """One day of the Powerwall charge level in fifteen-minute steps, as soe in percent."""
        return self._day_history(site_id, "soe", time_zone, day)

    def set_backup_reserve(self, site_id: int, percent: int) -> Any:
        return self._call("POST", f"/api/1/energy_sites/{site_id}/backup", {"backup_reserve_percent": percent})

    def register_partner(self, domain: str) -> Any:
        """Register the app's domain with the Fleet API region, once per region."""
        token = http.request_json(
            "POST",
            TOKEN_URL,
            form={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "audience": self.base_url,
                "scope": PARTNER_SCOPES,
            },
        )["access_token"]
        return http.request_json(
            "POST",
            f"{self.base_url}/api/1/partner_accounts",
            headers={"Authorization": f"Bearer {token}"},
            json_body={"domain": domain},
        )
