"""Bearer credentials separated from the scheme by more than one space.

RFC 9110 section 11.4 defines ``credentials = auth-scheme [ 1*SP ( token68 /
#auth-param ) ]``: one *or more* spaces may separate the scheme from the
credential. ``Authorization: Bearer  sekrit`` (two spaces) is therefore a
well-formed bearer credential for the token ``sekrit``.

Both bearer parsers in EasyCat split the header with ``partition(" ")`` and
keep everything after the first space as the credential, so the extra space
becomes part of the compared value and a correct token is rejected:

- :class:`easycat._internal.auth.BearerTokenAuth` (WebSocket, WebRTC,
  WebTransport, and the server routes) reports it as ``"invalid"``.
- :func:`easycat.telephony.bearer_token_matches` (the Twilio call API) returns
  ``False``.

The tests pin the accepted multi-space form; the controls pin the rejected
shapes (wrong token, blank credential, tab separator).
"""

from __future__ import annotations

import pytest

from easycat._internal.auth import (
    BearerTokenAuth,
    from_aiohttp_request,
    from_h3_headers,
    from_websocket,
)
from easycat.telephony import bearer_token_matches

TOKEN = "sekrit"

_MULTI_SPACE_HEADERS = [
    pytest.param(f"Bearer  {TOKEN}", id="two-spaces"),
    pytest.param(f"Bearer   {TOKEN}", id="three-spaces"),
    pytest.param(f"bearer  {TOKEN}", id="lowercase-scheme-two-spaces"),
]


class _AiohttpReq:
    """Minimal aiohttp-style request: ``.headers`` + ``.query`` mappings."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.query: dict[str, str] = {}


def _requests(header: str) -> list[object]:
    return [
        from_aiohttp_request(_AiohttpReq({"Authorization": header})),
        from_websocket({"Authorization": header}, "/ws"),
        from_h3_headers([(b"authorization", header.encode("latin-1"))], "/wt"),
    ]


@pytest.mark.parametrize("header", _MULTI_SPACE_HEADERS)
def test_bearer_token_auth_accepts_multiple_spaces_after_scheme(header: str) -> None:
    auth = BearerTokenAuth(token=TOKEN)
    for request in _requests(header):
        result = auth.authorize(request)  # type: ignore[arg-type]
        assert result.allowed is True
        assert result.reason == "allowed"


@pytest.mark.parametrize("header", _MULTI_SPACE_HEADERS)
def test_twilio_bearer_token_matches_accepts_multiple_spaces_after_scheme(header: str) -> None:
    assert bearer_token_matches(header, TOKEN) is True


# ── Controls ─────────────────────────────────────────────────────────


def test_bearer_single_space_is_accepted_by_both_parsers() -> None:
    auth = BearerTokenAuth(token=TOKEN)
    for request in _requests(f"Bearer {TOKEN}"):
        assert auth.authorize(request).allowed is True  # type: ignore[arg-type]
    assert bearer_token_matches(f"Bearer {TOKEN}", TOKEN) is True


@pytest.mark.parametrize("header", ["Bearer  wrong", "Bearer   wrong"])
def test_wrong_token_after_multiple_spaces_stays_invalid(header: str) -> None:
    auth = BearerTokenAuth(token=TOKEN)
    for request in _requests(header):
        result = auth.authorize(request)  # type: ignore[arg-type]
        assert result.allowed is False
        assert result.reason == "invalid"
    assert bearer_token_matches(header, TOKEN) is False


def test_blank_credential_after_multiple_spaces_never_authorizes() -> None:
    auth = BearerTokenAuth(token=TOKEN)
    for request in _requests("Bearer   "):
        assert auth.authorize(request).allowed is False  # type: ignore[arg-type]
    assert bearer_token_matches("Bearer   ", TOKEN) is False


def test_tab_separator_is_not_a_bearer_credential() -> None:
    # RFC 9110 allows only SP between scheme and credential, never HTAB.
    auth = BearerTokenAuth(token=TOKEN)
    for request in _requests(f"Bearer\t{TOKEN}"):
        assert auth.authorize(request).allowed is False  # type: ignore[arg-type]
    assert bearer_token_matches(f"Bearer\t{TOKEN}", TOKEN) is False


@pytest.mark.parametrize("header", [f"Bearer {TOKEN}", f"Bearer  {TOKEN}"])
def test_configured_token_with_leading_space_still_authorizes(header: str) -> None:
    # A header credential never keeps a leading SP once ``1*SP`` is skipped,
    # so a configured token's leading SP is skipped the same way.
    auth = BearerTokenAuth(token=f" {TOKEN}")
    for request in _requests(header):
        assert auth.authorize(request).allowed is True  # type: ignore[arg-type]
    assert bearer_token_matches(header, f" {TOKEN}") is True


def test_all_space_configured_token_never_authorizes() -> None:
    assert bearer_token_matches("Bearer   ", "   ") is False
    assert bearer_token_matches("Bearer  x", "   ") is False
