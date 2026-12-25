"""Which hosts and web pages are of this computer, and how access tokens are compared.

The transports, the servers, the checks in :mod:`easycat._internal.auth` and the
debugger's origin guard use these.
"""

from __future__ import annotations

from collections.abc import Iterable
from hmac import compare_digest
from ipaddress import ip_address
from urllib.parse import urlsplit

__all__ = [
    "constant_time_strings_equal",
    "is_loopback_host",
    "is_loopback_origin",
    "normalize_auth_token",
    "origin_names",
]


def constant_time_strings_equal(candidate: str, expected: str) -> bool:
    """Compare untrusted strings in constant time, denying non-ASCII inputs.

    :func:`hmac.compare_digest` raises :class:`TypeError` for non-ASCII
    strings. Authentication boundaries should treat either a hostile
    credential or a misconfigured expected token as a clean mismatch rather
    than leaking that exception into an HTTP/WebSocket handler.
    """
    return candidate.isascii() and expected.isascii() and compare_digest(candidate, expected)


def normalize_auth_token(token: str | None) -> str | None:
    """Treat blank or whitespace-only tokens as no token at all.

    An empty string is not a usable secret: ``Authorization: Bearer `` would
    otherwise pass ``compare_digest("", "")``. Normalizing blank tokens to
    ``None`` keeps the public-bind guard and request authorization in sync.
    """
    if token is None or not token.strip():
        return None
    return token


def is_loopback_host(host: str | None) -> bool:
    if host is None:
        return False
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        addr = ip_address(normalized)
    except ValueError:
        return False
    # ``IPv6Address.is_loopback`` only unwraps IPv4-mapped addresses
    # (``::ffff:127.0.0.1``) on Python 3.13+; unwrap explicitly so the
    # answer is the same on every supported interpreter.
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        return mapped.is_loopback
    return addr.is_loopback


def is_loopback_origin(origin: str) -> bool:
    """Whether a web page with this ``Origin`` was served by this computer."""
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


def origin_names(origins: str | Iterable[str]) -> tuple[str, ...]:
    """Return a setting with one origin or several as browsers write them, without a slash."""
    return tuple(
        origin.rstrip("/") for origin in ((origins,) if isinstance(origins, str) else origins)
    )
