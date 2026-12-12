"""Talks to the SCSRA website's driver-card endpoints (scsra-website, home/api.py).

Config: SITE_URL, SITE_DRAFT_TOKEN, and - while the site sits behind Cloudflare
Access - CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET (a service token). The
secrets come from OpenBao (sim-league-bot/site), see secrets.py. Nothing here
can publish: the site only ever stores a draft for an admin to review.

Blocking calls: run them with asyncio.to_thread.
"""
import os

import httpx

DEFAULT_SITE_URL = "https://dev.scsra.net"


class SiteError(Exception):
    """A short, secret-free explanation suitable for an admin channel."""


def base_url() -> str:
    return (os.environ.get("SITE_URL") or DEFAULT_SITE_URL).rstrip("/")


def _headers() -> dict:
    token = os.environ.get("SITE_DRAFT_TOKEN", "")
    if not token:
        raise SiteError("SITE_DRAFT_TOKEN is not configured")
    headers = {"Authorization": f"Bearer {token}"}
    client_id = os.environ.get("CF_ACCESS_CLIENT_ID")
    secret = os.environ.get("CF_ACCESS_CLIENT_SECRET")
    if client_id and secret:
        headers["CF-Access-Client-Id"] = client_id
        headers["CF-Access-Client-Secret"] = secret
    return headers


def _call(method: str, path: str, **kwargs) -> dict:
    try:
        # Redirects are not followed: a redirect means Cloudflare Access wants a login.
        response = httpx.request(method, base_url() + path, headers=_headers(), timeout=20, **kwargs)
    except httpx.HTTPError as exc:
        raise SiteError(f"could not reach the website ({type(exc).__name__})") from exc
    if response.status_code in (301, 302, 303, 307, 403):
        raise SiteError(f"Cloudflare Access refused the request (HTTP {response.status_code}); check the service token")
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code not in (200, 201):
        raise SiteError(f"website said HTTP {response.status_code}: {body.get('error', 'no detail')}")
    return body


def blank_cards() -> list:
    """[{"car_number": 5, "name": "..."}] - published driver pages with nothing but name and number."""
    drivers = _call("GET", "/api/driver-drafts/blank/").get("drivers")
    if not isinstance(drivers, list):
        raise SiteError("unexpected reply from the website")
    return drivers


def send_card(payload: dict) -> tuple:
    """Save a draft on the driver's existing page. Returns (full admin edit link, warning or "")."""
    body = _call("POST", "/api/driver-drafts/", json={**payload, "update_existing": True})
    return base_url() + str(body.get("edit_url", "/admin/")), str(body.get("warning", ""))


def missing_ids() -> list:
    """[{"car_number": 5, "name": "..."}] - published driver pages with no iRacing customer ID."""
    drivers = _call("GET", "/api/driver-ids/missing/").get("drivers")
    if not isinstance(drivers, list):
        raise SiteError("unexpected reply from the website")
    return drivers


def send_cust_id(name: str, car_number: int, cust_id: int) -> None:
    _call("POST", "/api/driver-ids/", json={"name": name, "car_number": car_number, "iracing_cust_id": cust_id})


def missing_links() -> list:
    """[{"car_number": 5, "name": "..."}] - published driver pages no Discord account can sign in to yet."""
    drivers = _call("GET", "/api/driver-links/missing/").get("drivers")
    if not isinstance(drivers, list):
        raise SiteError("unexpected reply from the website")
    return drivers


def send_link(name: str, car_number: int, discord_id: str) -> None:
    _call("POST", "/api/driver-links/", json={"name": name, "car_number": car_number, "discord_id": str(discord_id)})
