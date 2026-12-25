"""One-time tokens that let a phone provider open the media stream of one call."""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from easycat._internal.numeric import is_finite_number

STREAM_TOKEN_PARAMETER = "EasyCatStreamToken"


@dataclass(frozen=True)
class _StreamGrant:
    token: str
    expires_at: float
    claims: tuple[tuple[str, str], ...]


class StreamTokenStore:
    """Issue and consume one-time tokens for media streams.

    The tokens live in memory: the process that issues a token also consumes it
    from the ``start`` event of the stream. Apps that run several replicas can
    pass their own validator in the config of the transport.
    """

    def __init__(self, *, ttl_s: float = 300.0, now: Callable[[], float] = time.time) -> None:
        if not is_finite_number(ttl_s) or ttl_s <= 0:
            raise ValueError("ttl_s must be a finite positive number")
        self._ttl_s = float(ttl_s)
        self._now = now
        self._pending: dict[str, _StreamGrant] = {}
        self._idempotent: dict[str, _StreamGrant] = {}
        # Calls are placed from a worker thread, and answered on the event loop.
        self._lock = threading.RLock()

    def issue(
        self,
        *,
        idempotency_key: str | None = None,
        claims: Mapping[str, str] | None = None,
    ) -> str:
        """Return a token that exactly one later ``consume`` accepts.

        Reusing an idempotency key returns the outstanding token while it is
        still unconsumed. After that, a retried webhook gets a fresh token with
        the same claims, so its media stream can connect. A token that was
        consumed is never accepted again.
        """
        normalized_claims = tuple(
            sorted((str(name), str(value)) for name, value in (claims or {}).items() if value)
        )
        with self._lock:
            return self._issue(idempotency_key, normalized_claims)

    def _issue(self, idempotency_key: str | None, claims: tuple[tuple[str, str], ...]) -> str:
        self._prune_expired()
        if idempotency_key:
            existing = self._idempotent.get(idempotency_key)
            if existing is not None:
                if existing.claims != claims:
                    raise ValueError("idempotency_key cannot be reused with different claims")
                if existing.token in self._pending:
                    return existing.token

        grant = _StreamGrant(
            token=secrets.token_urlsafe(32),
            expires_at=self._now() + self._ttl_s,
            claims=claims,
        )
        self._pending[grant.token] = grant
        if idempotency_key:
            self._idempotent[idempotency_key] = grant
        return grant.token

    def sign_url(
        self,
        stream_url: str,
        *,
        idempotency_key: str | None = None,
        claims: Mapping[str, str] | None = None,
    ) -> str:
        """Return ``stream_url`` with a fresh token in its query."""
        parts = urlsplit(stream_url)
        token = self.issue(idempotency_key=idempotency_key, claims=claims)
        query = f"{parts.query}&" if parts.query else ""
        return urlunsplit(
            parts._replace(
                path=parts.path or "/", query=f"{query}{STREAM_TOKEN_PARAMETER}={token}"
            )
        )

    def issue_parameter(self) -> dict[str, str]:
        """Return the TwiML ``<Parameter>`` mapping for a fresh token."""
        return {STREAM_TOKEN_PARAMETER: self.issue()}

    def consume(self, token: str) -> bool:
        """Validate and consume a token, returning ``False`` on replay/expiry."""
        with self._lock:
            return self._consume(token, start=None)

    def consume_start(self, context: StreamTokenContext) -> bool:
        """Consume a token only when its bound webhook claims match ``start``."""
        start = {"callSid": context.call_sid, "customParameters": context.parameters}
        with self._lock:
            return self._consume(context.token, start=start)

    def _consume(self, token: str, *, start: Mapping[str, Any] | None) -> bool:
        self._prune_expired()
        grant = self._pending.pop(token, None)
        return grant is not None and _grant_claims_match(grant.claims, start)

    def _prune_expired(self) -> None:
        now = self._now()
        for grants in (self._pending, self._idempotent):
            for key in [key for key, grant in grants.items() if grant.expires_at < now]:
                del grants[key]


def _grant_claims_match(
    claims: tuple[tuple[str, str], ...],
    start: Mapping[str, Any] | None,
) -> bool:
    if not claims:
        return True
    if start is None:
        return False
    custom_parameters = start.get("customParameters")
    params = custom_parameters if isinstance(custom_parameters, Mapping) else {}
    for name, expected in claims:
        actual = start.get("callSid") if name == "CallSid" else params.get(name)
        if not isinstance(actual, (str, int)) or isinstance(actual, bool):
            return False
        if str(actual) != expected:
            return False
    return True


@dataclass(frozen=True, slots=True)
class StreamTokenContext:
    """Stream-token validation context from a provider's ``start`` frame."""

    token: str
    call_sid: str | None
    stream_sid: str | None
    parameters: Mapping[str, str]


__all__ = [
    "STREAM_TOKEN_PARAMETER",
    "StreamTokenContext",
    "StreamTokenStore",
]
