"""Small JSON and text HTTP helpers on the standard library."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

USER_AGENT = "sunshinezone"
TIMEOUT_SECONDS = 30


class HttpError(Exception):
    def __init__(self, method: str, url: str, status: int, body: str):
        # The URL loses its query string because a query can carry a code or key.
        safe_url = url.split("?", 1)[0]
        super().__init__(f"{method} {safe_url} returned HTTP {status}: {body[:500]}")
        self.status = status
        self.body = body


def request(
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    form: dict[str, str] | None = None,
) -> str:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    data = None
    all_headers = {"User-Agent": USER_AGENT, "Accept": "application/json, text/plain, */*"}
    if json_body is not None:
        data = json.dumps(json_body).encode()
        all_headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        all_headers["Content-Type"] = "application/x-www-form-urlencoded"
    all_headers.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=all_headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise HttpError(method, url, exc.code, body) from None


def request_json(method: str, url: str, **kwargs: Any) -> Any:
    text = request(method, url, **kwargs)
    return json.loads(text) if text.strip() else None
