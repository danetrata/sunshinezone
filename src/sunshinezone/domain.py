"""Checks that the app domain serves the public key the Fleet API asks for."""

from __future__ import annotations

import base64
import binascii
from typing import Callable

from . import http

KEY_PATH = "/.well-known/appspecific/com.tesla.3p.public-key.pem"
PLACEHOLDER_DOMAINS = ("", "example.com")
PEM_HEAD = "-----BEGIN PUBLIC KEY-----"
PEM_TAIL = "-----END PUBLIC KEY-----"
# The Fleet API accepts only keys on the P-256 curve, and this OID names that curve in the key's DER.
P256_OID = bytes.fromhex("06082a8648ce3d030107")


def key_url(domain: str) -> str:
    return f"https://{domain}{KEY_PATH}"


def domain_problems(domain: str) -> list[str]:
    problems = []
    if domain in PLACEHOLDER_DOMAINS:
        problems.append("set tesla.domain in the config to the domain that serves the public key")
    elif "://" in domain or "/" in domain:
        problems.append(f"tesla.domain must be a bare host name such as battery.example.org, not {domain!r}")
    # The Tesla app portal rejects a domain that contains the word, so this check flags the domain first.
    if "tesla" in domain.lower():
        problems.append("the Tesla app portal rejects a domain that contains the word tesla")
    return problems


def pem_der(text: str) -> bytes | None:
    text = text.strip()
    if not (text.startswith(PEM_HEAD) and text.endswith(PEM_TAIL)):
        return None
    body = "".join(text[len(PEM_HEAD) : -len(PEM_TAIL)].split())
    try:
        return base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None


def key_problems(served: str, local: str | None = None) -> list[str]:
    der = pem_der(served)
    if der is None:
        return ["the domain does not serve a PEM public key at that path"]
    if P256_OID not in der:
        return ["the served key is not an EC key on the P-256 (prime256v1) curve"]
    if local is not None and pem_der(local) != der:
        return ["the served key differs from the local public key"]
    return []


def check_domain(
    domain: str,
    local_key: str | None = None,
    fetch: Callable[..., str] = http.request,
) -> tuple[str, list[str]]:
    """Return the key URL and the problems found, where no problems means the domain is ready."""
    url = key_url(domain)
    problems = domain_problems(domain)
    if problems:
        return url, problems
    try:
        served = fetch("GET", url)
    except Exception as exc:  # noqa: BLE001  A DNS, TLS, or HTTP failure each means the domain is not ready.
        return url, [f"could not fetch the key: {exc}"]
    return url, key_problems(served, local_key)
