"""Refusal of cross-origin requests to the loopback debugger."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from easycat._internal.net import is_loopback_host

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _origin_is_safe(origin: str) -> bool:
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError:
        return False
    return not (
        parsed.scheme not in {"http", "https"}
        or not is_loopback_host(parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or port == 0
    )


def _host_is_safe(host: str) -> bool:
    if not host:
        return False
    try:
        parsed = urlsplit(f"//{host}")
        port = parsed.port
    except ValueError:
        return False
    return bool(
        is_loopback_host(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
        and not parsed.path
        and not parsed.query
        and not parsed.fragment
        and port != 0
    )


def _origin_matches_request(origin: str, *, scheme: str, host: str) -> bool:
    """Return whether an Origin is the request's exact normalized origin."""
    if not _origin_is_safe(origin) or scheme not in {"http", "https"}:
        return False
    try:
        parsed_origin = urlsplit(origin)
        parsed_request = urlsplit(f"{scheme}://{host}")
        origin_port = parsed_origin.port or (443 if parsed_origin.scheme == "https" else 80)
        request_port = parsed_request.port or (443 if scheme == "https" else 80)
    except ValueError:
        return False
    return (
        parsed_origin.scheme == scheme
        and parsed_origin.hostname == parsed_request.hostname
        and origin_port == request_port
    )


def make_origin_guard(web: Any, *, allow_remote: bool) -> Any:
    """Build the aiohttp middleware that refuses cross-origin requests.

    Four checks layered for defense-in-depth:

    1. ``Host`` must be an exact loopback hostname/address, blocking
       DNS-rebinding hostnames such as ``localhost.attacker.example``.
    2. ``Origin`` header, when present, must match the request's exact
       scheme, hostname, and effective port. Browsers always send Origin
       on cross-origin fetches, ws upgrades, and POST.
    3. ``Sec-Fetch-Site`` (set by all modern browsers) must be
       ``same-origin``, ``same-site``, or ``none`` (top-level nav).
       Any cross-site value is refused regardless of Origin.
    4. State-changing methods (POST/PUT/PATCH/DELETE) require an
       ``application/json`` content type and a present, safe
       Origin — kills the simple-form-POST CSRF vector that
       browsers wave through without preflight.

    ``allow_remote=True`` disables all four: callers who want
    network exposure are on their own.
    """

    @web.middleware
    async def origin_guard(request: Any, handler: Any) -> Any:
        if allow_remote:
            return await handler(request)
        host = request.headers.get("Host", "")
        origin = request.headers.get("Origin", "")
        site = request.headers.get("Sec-Fetch-Site", "")
        if not _host_is_safe(host):
            return web.Response(status=403, text="non-loopback host refused")
        if site and site not in ("same-origin", "same-site", "none"):
            return web.Response(status=403, text="cross-site requests refused")
        if origin and not _origin_matches_request(
            origin,
            scheme=request.scheme,
            host=host,
        ):
            return web.Response(status=403, text="cross-origin requests refused")
        if request.method in _STATE_CHANGING_METHODS:
            ctype = (request.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype != "application/json":
                return web.Response(
                    status=415, text="state-changing requests must use application/json"
                )
            # On state-changing requests, a missing Origin from a
            # browser is suspicious — refuse rather than trust the
            # caller blindly.  Server-to-server clients can pass an
            # explicit same-origin value or use ``allow_remote``.
            if not origin:
                return web.Response(
                    status=403, text="state-changing requests require an Origin header"
                )
        return await handler(request)

    return origin_guard
