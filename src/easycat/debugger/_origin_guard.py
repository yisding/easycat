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
    """Return the middleware that lets only our own page, on this computer, ask for anything.

    A page on another site can send requests to this server through the browser of the user. So

    1. ``Host`` must be this computer, or a foreign name could point here (DNS rebinding);
    2. ``Origin``, when the browser sends it, must be exactly this server;
    3. ``Sec-Fetch-Site`` must not say that the request comes from another site;
    4. a request that changes something must be JSON and have an ``Origin``, because a plain HTML
       form can be neither.

    ``allow_remote=True`` turns all of this off.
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
            if not origin:
                return web.Response(
                    status=403, text="state-changing requests require an Origin header"
                )
        return await handler(request)

    return origin_guard
