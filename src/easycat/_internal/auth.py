"""Token checks and the safe-bind guard shared by every network server.

* :class:`AuthPolicy` decides whether one request is allowed.
  :class:`BearerTokenAuth` is the implementation the servers use; a server
  without a policy is open.
* :func:`enforce_bind_guard` refuses to bind a non-loopback host without a token.
  ``unsafe_allow_no_auth=True`` is the only way around it.

:meth:`AuthPolicy.authorize` is synchronous because it runs inside synchronous
handshake hooks. The ``from_*`` adapters copy only the two credential fields out
of a request, so a token cannot leak through a logged or echoed request object.

This module imports no server library, so ``import easycat.server`` stays light.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from easycat._internal.credentials import has_usable_credential
from easycat._internal.net import constant_time_strings_equal, is_loopback_host

EASYCAT_SERVE_TOKEN_ENV = "EASYCAT_SERVE_TOKEN"

AuthReason = Literal["allowed", "missing", "invalid"]
_BindResult = TypeVar("_BindResult")


@runtime_checkable
class RequestLike(Protocol):
    """The minimal request shape the auth layer reads.

    It abstracts the three server request shapes (aiohttp ``.headers`` /
    ``.query``, raw-WebSocket ``Headers`` + ``path``, and aioquic HTTP/3 header
    tuples) down to the only two credential-bearing fields. Concrete adapters
    build a frozen :class:`_Request` from each shape so nothing carries the raw
    request object into anything that might be echoed.
    """

    @property
    def authorization_header(self) -> str | None:
        """The raw ``Authorization`` header value, or ``None``."""
        ...

    @property
    def query_token(self) -> str | None:
        """The ``?token=`` query value, or ``None``."""
        ...


@dataclass(frozen=True)
class _Request:
    """A frozen credential snapshot — never the raw transport request.

    Only the two credential fields are copied in; the raw object is discarded
    so a token cannot leak through an echoed/dumped request.
    """

    authorization_header: str | None
    query_token: str | None


def from_aiohttp_request(request: object) -> _Request:
    """Adapt an aiohttp-style request (``.headers`` / ``.query``).

    Used by the WebRTC signaling handlers, whose request exposes a mapping-like
    ``.headers`` and ``.query``. Missing attributes degrade to ``None`` so a
    fake/partial request never raises here.
    """
    headers = getattr(request, "headers", None)
    auth = headers.get("Authorization") if headers is not None else None
    query = getattr(request, "query", None)
    token = query.get("token") if query is not None else None
    return _Request(authorization_header=auth, query_token=token)


def _query_token_from_path(path: str) -> str | None:
    from urllib.parse import parse_qs, urlsplit

    try:
        query = urlsplit(path).query
    except ValueError:
        return None
    return parse_qs(query).get("token", [None])[0]


# Stand-in ``Authorization`` value for a header that could not be read. The
# non-ASCII credential can never match a token (``constant_time_strings_equal``
# denies non-ASCII), so :class:`BearerTokenAuth` reports it as ``"invalid"``.
_UNREADABLE_AUTHORIZATION = "Bearer \ufffd"


def _websocket_authorization(headers: Any) -> str | None:
    """Read ``Authorization`` from websocket headers without ever raising.

    ``websockets`` ``Headers.get`` raises ``MultipleValuesError`` (a
    ``LookupError``, not a ``KeyError``) when the header repeats, so read every
    value via ``get_all`` instead (a ``None`` result, as from the stdlib
    ``email.message.Message`` family, means absent). Exactly one value is used
    as-is; repeated values are combined RFC 9110-style (``", "``), which never
    matches a single bearer token, so an ambiguous credential fails closed even
    when one copy is correct. Any ``LookupError`` from a partial mapping is
    treated as invalid.
    """
    if headers is None:
        return None
    try:
        get_all = getattr(headers, "get_all", None)
        if get_all is None:
            single: str | None = headers.get("Authorization")
            return single
        # stdlib ``email.message.Message`` / ``http.client.HTTPMessage``
        # return ``None`` (their ``failobj``) for an absent header.
        values: list[str] = list(get_all("Authorization") or ())
    except LookupError:
        return _UNREADABLE_AUTHORIZATION
    if not values:
        return None
    return ", ".join(values)


def from_websocket(headers: Any, path: str) -> _Request:
    """Adapt a raw-websocket request (``Headers`` + handshake ``path``).

    Used by the WebSocket ``process_request`` hook, which receives a
    ``websockets`` ``Headers`` mapping and the handshake ``path`` carrying the
    query string (e.g. ``/voice?token=...``). A repeated ``Authorization``
    header never raises: it yields a credential that is rejected as invalid.
    """
    auth = _websocket_authorization(headers)
    return _Request(
        authorization_header=auth,
        query_token=_query_token_from_path(path),
    )


def from_h3_headers(headers: list[tuple[bytes, bytes]], path: str) -> _Request:
    """Adapt HTTP/3 CONNECT headers from aioquic.

    HTTP/3 field names are lowercase bytes. Decode the authorization value with
    latin-1 so every byte maps deterministically; :class:`BearerTokenAuth`
    rejects non-ASCII credentials cleanly rather than raising. The full
    ``:path`` is retained for the explicit ``?token=`` opt-in needed by browser
    WebTransport clients, whose constructor cannot set arbitrary headers.
    """
    authorization: str | None = None
    for name, value in headers:
        if name.lower() == b"authorization":
            authorization = value.decode("latin-1")
            break
    return _Request(
        authorization_header=authorization,
        query_token=_query_token_from_path(path),
    )


@dataclass(frozen=True)
class AuthResult:
    """The outcome of :meth:`AuthPolicy.authorize`.

    ``reason`` distinguishes a missing credential (``"missing"``) from a
    present-but-wrong one (``"invalid"``). It is the ``easycat.auth_result``
    metric label.
    """

    allowed: bool
    reason: AuthReason


_ALLOWED = AuthResult(allowed=True, reason="allowed")
_MISSING = AuthResult(allowed=False, reason="missing")
_INVALID = AuthResult(allowed=False, reason="invalid")


@runtime_checkable
class AuthPolicy(Protocol):
    """A synchronous request authorizer (see module docstring for sync rationale)."""

    def authorize(self, request: RequestLike) -> AuthResult:
        """Return whether ``request`` is authorized."""
        ...


@dataclass
class BearerTokenAuth:
    """A constant-time bearer-token policy.

    Accepts ``Authorization: Bearer <token>`` always, and a ``?token=`` query
    value ONLY when ``allow_query_token=True``. That is off by default because
    URLs end up in logs; browser WebSocket and WebTransport clients, which
    cannot set handshake headers, need it. Comparison is constant-time via
    :func:`hmac.compare_digest`.
    """

    token: str = field(repr=False)
    allow_query_token: bool = False

    def authorize(self, request: RequestLike) -> AuthResult:
        # A blank/whitespace token is not a usable secret: never authorize
        # against it. Otherwise ``compare_digest("", "")`` would accept an empty
        # ``Authorization: Bearer `` credential. An open server has no policy at
        # all, so a blank-token policy denies every request.
        if not has_usable_credential(self.token):
            return _MISSING
        header = request.authorization_header
        if header is not None:
            scheme, separator, credential = header.partition(" ")
            if separator == " " and scheme.lower() == "bearer":
                # RFC 9110 / RFC 6750: ``1*SP`` separates scheme and credential.
                # Only SP is skipped; a tab separator stays rejected.  A header
                # credential can then never start with SP, so a configured
                # token's leading SP is skipped the same way.
                return (
                    _ALLOWED
                    if constant_time_strings_equal(credential.lstrip(" "), self.token.lstrip(" "))
                    else _INVALID
                )
        if self.allow_query_token:
            query_token = request.query_token
            if query_token is not None:
                return _ALLOWED if self._token_matches(query_token) else _INVALID
        return _MISSING

    def _token_matches(self, credential: str) -> bool:
        """Constant-time match guarded against non-ASCII on either side.

        ``hmac.compare_digest`` raises ``TypeError`` on a non-ASCII ``str``, so
        guard both inputs: a non-ASCII *credential* (attacker-controlled) can
        never equal an ASCII token, and a non-ASCII *configured token*
        (operator misconfiguration) must deny every request rather than turn
        each authorized-endpoint hit into an HTTP 500 — the auth checks in the
        WebRTC routes are try-less, so an unguarded ``TypeError`` would
        propagate as a 500 DoS / confusing diagnostic instead of a clean 401.
        """
        return constant_time_strings_equal(credential, self.token)


def bearer_auth_from_env(
    env_var: str = EASYCAT_SERVE_TOKEN_ENV,
    *,
    allow_query_token: bool = False,
) -> BearerTokenAuth | None:
    """Build a :class:`BearerTokenAuth` from ``EASYCAT_SERVE_TOKEN`` (or another env var).

    Returns ``None``, meaning no policy, when the variable is unset or blank.
    """
    token = os.getenv(env_var)
    if not has_usable_credential(token):
        return None
    return BearerTokenAuth(token=token, allow_query_token=allow_query_token)


def _policy_has_token(auth: AuthPolicy | None) -> bool:
    """Return whether ``auth`` carries a usable token (closes the bind guard)."""
    return has_usable_credential(getattr(auth, "token", None))


def enforce_bind_guard(
    host: str,
    *,
    auth: AuthPolicy | None,
    unsafe_allow_no_auth: bool = False,
) -> None:
    """Raise unless binding ``host`` is safe — the single structured guard.

    Binding a NON-loopback host with NO token RAISES :class:`ValueError` unless
    ``unsafe_allow_no_auth=True`` (the only escape hatch). A loopback bind, a
    bind with a token-bearing policy, or an explicit ``unsafe_allow_no_auth``
    all pass. The WebSocket, WebRTC, and WebTransport servers share this guard,
    so no general-purpose server can be public by accident.
    """
    if is_loopback_host(host) or _policy_has_token(auth) or unsafe_allow_no_auth:
        return
    raise ValueError(
        f"Refusing to bind {host!r} without a token. Configure an AuthPolicy "
        f"with a token (e.g. {EASYCAT_SERVE_TOKEN_ENV}) when serving beyond "
        "loopback, or pass unsafe_allow_no_auth=True to bind an unauthenticated "
        "endpoint."
    )


async def authorized_bind(
    host: str,
    *,
    auth: AuthPolicy | None,
    binder: Callable[[str], Awaitable[_BindResult]],
    unsafe_allow_no_auth: bool = False,
) -> _BindResult:
    """Authorize ``host`` immediately before invoking one async binder.

    Passing the guarded host into the binder makes the guard part of the
    socket-opening capability: a rejected bind cannot even construct the
    backend awaitable, and an accepted callback cannot accidentally close over
    a different host. Backend exceptions and return values propagate unchanged.
    """
    enforce_bind_guard(
        host,
        auth=auth,
        unsafe_allow_no_auth=unsafe_allow_no_auth,
    )
    return await binder(host)
