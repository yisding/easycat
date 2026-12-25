"""Token checks and the safe-bind guard shared by every network server.

* :class:`AuthPolicy` decides whether one request is allowed. :func:`auth_for`
  returns the policy of a server: :class:`BearerTokenAuth` when it has a token,
  :class:`LocalPagesAuth` when it has none, and no policy when it is open to
  everybody on purpose.
* :func:`enforce_bind_guard` refuses to bind a non-loopback host without a token.
  ``unsafe_allow_no_auth=True`` is the only way around it.

:meth:`AuthPolicy.authorize` is synchronous because it runs inside synchronous
handshake hooks. The ``from_*`` adapters copy only the fields of
:class:`RequestLike` out of a request, so a token cannot leak through a logged or
echoed request object.

This module imports no server library, so ``import easycat.server`` stays light.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from easycat._internal.credentials import has_usable_credential
from easycat._internal.net import (
    constant_time_strings_equal,
    is_loopback_host,
    is_loopback_origin,
    normalize_auth_token,
    origin_names,
)

EASYCAT_SERVE_TOKEN_ENV = "EASYCAT_SERVE_TOKEN"

MISSING_TOKEN_MESSAGE = "Missing or invalid bearer token"
FOREIGN_PAGE_MESSAGE = (
    "This server has no token, so it answers only the web pages of this computer. "
    f"Set {EASYCAT_SERVE_TOKEN_ENV} to serve other pages"
)

AuthReason = Literal["allowed", "missing", "invalid", "foreign_page"]
_BindResult = TypeVar("_BindResult")


@runtime_checkable
class RequestLike(Protocol):
    """The minimal request shape the auth layer reads.

    It abstracts the three server request shapes (aiohttp ``.headers`` /
    ``.query``, raw-WebSocket ``Headers`` + ``path``, and aioquic HTTP/3 header
    tuples) down to the fields that decide who may come in. Concrete adapters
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

    @property
    def origin(self) -> str | None:
        """The web page that asks. ``None`` for a program that is no browser."""
        ...


@dataclass(frozen=True)
class _Request:
    """What the auth layer reads of a request — never the raw transport request."""

    authorization_header: str | None
    query_token: str | None
    origin: str | None = None


def from_aiohttp_request(request: object) -> _Request:
    """Adapt an aiohttp-style request (``.headers`` / ``.query``).

    Used by the WebRTC signaling handlers, whose request exposes a mapping-like
    ``.headers`` and ``.query``. Missing attributes degrade to ``None`` so a
    fake/partial request never raises here.
    """
    headers = getattr(request, "headers", None)
    auth = headers.get("Authorization") if headers is not None else None
    origin = headers.get("Origin") if headers is not None else None
    query = getattr(request, "query", None)
    token = query.get("token") if query is not None else None
    return _Request(authorization_header=auth, query_token=token, origin=origin)


def _query_token_from_path(path: str) -> str | None:
    from urllib.parse import parse_qs, urlsplit

    try:
        query = urlsplit(path).query
    except ValueError:
        return None
    return parse_qs(query).get("token", [None])[0]


# Stand-in value for a header that could not be read. It is not ASCII, so it is no
# origin of this computer, and it can never match a token
# (``constant_time_strings_equal`` denies non-ASCII).
_UNREADABLE_HEADER = "Bearer \ufffd"


def _websocket_header(headers: Any, name: str) -> str | None:
    """Read one of the websocket headers without ever raising.

    ``websockets`` ``Headers.get`` raises ``MultipleValuesError`` (a
    ``LookupError``, not a ``KeyError``) when the header repeats, so read every
    value via ``get_all`` instead (a ``None`` result, as from the stdlib
    ``email.message.Message`` family, means absent). Exactly one value is used
    as-is; repeated values are combined RFC 9110-style (``", "``), which matches
    no token and no origin, so an ambiguous header fails closed even when one copy
    is correct. Any ``LookupError`` from a partial mapping is treated as invalid.
    """
    if headers is None:
        return None
    try:
        get_all = getattr(headers, "get_all", None)
        if get_all is None:
            single: str | None = headers.get(name)
            return single
        # stdlib ``email.message.Message`` / ``http.client.HTTPMessage``
        # return ``None`` (their ``failobj``) for an absent header.
        values: list[str] = list(get_all(name) or ())
    except LookupError:
        return _UNREADABLE_HEADER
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
    return _Request(
        authorization_header=_websocket_header(headers, "Authorization"),
        query_token=_query_token_from_path(path),
        origin=_websocket_header(headers, "Origin"),
    )


def from_h3_headers(headers: list[tuple[bytes, bytes]], path: str) -> _Request:
    """Adapt HTTP/3 CONNECT headers from aioquic.

    HTTP/3 field names are lowercase bytes. Decode the values with latin-1 so every
    byte maps deterministically; :class:`BearerTokenAuth` rejects non-ASCII
    credentials cleanly rather than raising. The full ``:path`` is retained for the
    explicit ``?token=`` opt-in needed by browser WebTransport clients, whose
    constructor cannot set arbitrary headers.
    """

    def first(wanted: bytes) -> str | None:
        return next(
            (value.decode("latin-1") for name, value in headers if name.lower() == wanted), None
        )

    return _Request(
        authorization_header=first(b"authorization"),
        query_token=_query_token_from_path(path),
        origin=first(b"origin"),
    )


@dataclass(frozen=True)
class AuthResult:
    """The outcome of :meth:`AuthPolicy.authorize`.

    ``reason`` distinguishes a missing credential (``"missing"``) from a
    present-but-wrong one (``"invalid"``) and from a web page of another site
    (``"foreign_page"``). It is the ``easycat.auth_result`` metric label.
    """

    allowed: bool
    reason: AuthReason

    @property
    def refusal(self) -> tuple[HTTPStatus, str]:
        """The status and the sentence that answer a request which is not allowed."""
        if self.reason == "foreign_page":
            return HTTPStatus.FORBIDDEN, FOREIGN_PAGE_MESSAGE
        return HTTPStatus.UNAUTHORIZED, MISSING_TOKEN_MESSAGE


_ALLOWED = AuthResult(allowed=True, reason="allowed")
_MISSING = AuthResult(allowed=False, reason="missing")
_INVALID = AuthResult(allowed=False, reason="invalid")
_FOREIGN_PAGE = AuthResult(allowed=False, reason="foreign_page")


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


@dataclass(frozen=True)
class LocalPagesAuth:
    """The check of a server without a token: it answers no web page of another site.

    Such a server listens on this computer only, but every page that its user visits can
    connect to it too, and could talk to the bot and run its tools. The browser names the
    page in ``Origin``. A program that is no browser sends no such header.

    A page that says it is of this very server is refused as well, unless its address is a
    loopback address: any site can point its name at ``127.0.0.1`` (DNS rebinding).
    """

    #: Origins that may connect as well. ``"*"`` allows every page.
    allowed_origins: tuple[str, ...] = ()

    def authorize(self, request: RequestLike) -> AuthResult:
        origin = request.origin
        if origin is None or is_loopback_origin(origin):
            return _ALLOWED
        if "*" in self.allowed_origins or origin in self.allowed_origins:
            return _ALLOWED
        return _FOREIGN_PAGE


def auth_for(
    token: str | None,
    *,
    allow_query_token: bool = False,
    allowed_origins: str | Iterable[str] = (),
    unsafe_allow_no_auth: bool = False,
) -> AuthPolicy | None:
    """Return the check for each request to a server, or ``None`` when it has to answer all."""
    token = normalize_auth_token(token)
    if token is not None:
        return BearerTokenAuth(token=token, allow_query_token=allow_query_token)
    return None if unsafe_allow_no_auth else LocalPagesAuth(origin_names(allowed_origins))


def bearer_token_matches(header: str | None, token: str) -> bool:
    """Whether an ``Authorization`` header carries *token*. A blank *token* matches nothing."""
    request = _Request(authorization_header=header, query_token=None)
    return BearerTokenAuth(token).authorize(request).allowed


def policy_has_token(auth: AuthPolicy | None) -> bool:
    """Return whether ``auth`` carries a usable token."""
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
    if is_loopback_host(host) or policy_has_token(auth) or unsafe_allow_no_auth:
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
