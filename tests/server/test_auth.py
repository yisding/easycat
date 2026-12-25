"""Who may connect: bearer tokens, the ``?token=`` option, and the guard on public addresses."""

from __future__ import annotations

import pytest

from easycat._internal.auth import (
    BearerTokenAuth,
    authorized_bind,
    bearer_token_matches,
    enforce_bind_guard,
    from_aiohttp_request,
    from_h3_headers,
    from_websocket,
)


class _AiohttpReq:
    """Minimal aiohttp-style request: ``.headers`` + ``.query`` mappings."""

    def __init__(self, headers: dict[str, str], query: dict[str, str]) -> None:
        self.headers = headers
        self.query = query


class _WsHeaders(dict):
    """Stand-in for a ``websockets`` ``Headers`` mapping (``.get`` is enough)."""


# ── The Authorization header ─────────────────────────────────────────

_BEARER_TABLE = [
    # header, token of the server, answer
    ("Bearer sekrit", "sekrit", "allowed"),
    ("bearer sekrit", "sekrit", "allowed"),
    ("Bearer wrong", "sekrit", "invalid"),
    ("Basic sekrit", "sekrit", "missing"),
    ("", "sekrit", "missing"),
    (None, "sekrit", "missing"),
    # RFC 9110 allows one or more spaces before the token, but no tab.
    ("Bearer  sekrit", "sekrit", "allowed"),
    ("Bearer   sekrit", "sekrit", "allowed"),
    ("bearer  sekrit", "sekrit", "allowed"),
    ("Bearer  wrong", "sekrit", "invalid"),
    ("Bearer   wrong", "sekrit", "invalid"),
    ("Bearer   ", "sekrit", "invalid"),
    ("Bearer\tsekrit", "sekrit", "missing"),
    # So a space at the start of the configured token cannot arrive, and does not count.
    ("Bearer sekrit", " sekrit", "allowed"),
    ("Bearer  sekrit", " sekrit", "allowed"),
    # ``hmac.compare_digest`` raises TypeError on text that is not ASCII.
    ("Bearer café", "sekrit", "invalid"),
    ("Bearer sekrit", "café", "invalid"),
    ("Bearer café", "café", "invalid"),
    # A blank token is no secret: it lets nobody in, also not with a blank header.
    ("Bearer", "", "missing"),
    ("Bearer ", "", "missing"),
    ("Bearer anything", "", "missing"),
    ("", "", "missing"),
    (None, "", "missing"),
    ("Bearer   ", "   ", "missing"),
    ("Bearer  x", "   ", "missing"),
    ("Bearer \t", "\t", "missing"),
]


@pytest.mark.parametrize(("header", "token", "reason"), _BEARER_TABLE)
def test_every_server_reads_the_authorization_header_in_the_same_way(
    header: str | None, token: str, reason: str
) -> None:
    text = {} if header is None else {"Authorization": header}
    raw = [] if header is None else [(b"authorization", header.encode("latin-1"))]
    auth = BearerTokenAuth(token)

    for request in (
        from_aiohttp_request(_AiohttpReq(text, {})),
        from_websocket(_WsHeaders(text), "/ws"),
        from_h3_headers(raw, "/wt"),
    ):
        result = auth.authorize(request)
        assert (result.allowed, result.reason) == (reason == "allowed", reason)
    assert bearer_token_matches(header, token) is (reason == "allowed")


# ── The ?token= option ───────────────────────────────────────────────


def test_query_token_rejected_when_not_opted_in() -> None:
    # Default-OFF: a correct ``?token=`` value does not authenticate.
    auth = BearerTokenAuth(token="sekrit")
    result = auth.authorize(from_aiohttp_request(_AiohttpReq({}, {"token": "sekrit"})))
    assert result.allowed is False
    assert result.reason == "missing"


def test_query_token_accepted_when_opted_in() -> None:
    auth = BearerTokenAuth(token="sekrit", allow_query_token=True)
    result = auth.authorize(from_aiohttp_request(_AiohttpReq({}, {"token": "sekrit"})))
    assert result.allowed is True
    assert result.reason == "allowed"


def test_query_token_wrong_value_is_invalid_when_opted_in() -> None:
    auth = BearerTokenAuth(token="sekrit", allow_query_token=True)
    result = auth.authorize(from_aiohttp_request(_AiohttpReq({}, {"token": "wrong"})))
    assert result.allowed is False
    assert result.reason == "invalid"


def test_bearer_header_takes_precedence_over_query() -> None:
    auth = BearerTokenAuth(token="sekrit", allow_query_token=True)
    # Header wins: a correct header authorizes regardless of the query value.
    result = auth.authorize(
        from_aiohttp_request(_AiohttpReq({"Authorization": "Bearer sekrit"}, {"token": "wrong"}))
    )
    assert result.allowed is True


def test_bearer_non_ascii_query_credential_is_invalid_not_typeerror() -> None:
    auth = BearerTokenAuth(token="sekrit", allow_query_token=True)
    result = auth.authorize(from_aiohttp_request(_AiohttpReq({}, {"token": "café"})))
    assert result.allowed is False
    assert result.reason == "invalid"


def test_whitespace_token_does_not_authorize() -> None:
    auth = BearerTokenAuth(token="   ", allow_query_token=True)
    result = auth.authorize(from_aiohttp_request(_AiohttpReq({}, {"token": "   "})))
    assert result.allowed is False


# ── enforce_bind_guard ───────────────────────────────────────────────


def test_bind_guard_raises_for_non_loopback_without_token() -> None:
    with pytest.raises(ValueError) as exc:
        enforce_bind_guard("0.0.0.0", auth=None)
    message = str(exc.value)
    assert "0.0.0.0" in message
    assert "unsafe_allow_no_auth" in message


def test_bind_guard_allows_loopback_without_token() -> None:
    # No raise.
    enforce_bind_guard("127.0.0.1", auth=None)
    enforce_bind_guard("localhost", auth=None)
    enforce_bind_guard("::1", auth=None)


def test_bind_guard_allows_non_loopback_with_token() -> None:
    enforce_bind_guard("0.0.0.0", auth=BearerTokenAuth(token="sekrit"))


def test_bind_guard_rejects_non_loopback_with_whitespace_token() -> None:
    with pytest.raises(ValueError, match="without a token"):
        enforce_bind_guard("0.0.0.0", auth=BearerTokenAuth(token="   "))


def test_bind_guard_allows_non_loopback_with_unsafe_escape_hatch() -> None:
    enforce_bind_guard("0.0.0.0", auth=None, unsafe_allow_no_auth=True)


async def test_authorized_bind_rejects_before_constructing_binder() -> None:
    called = False

    async def binder(_host: str) -> object:
        nonlocal called
        called = True
        return object()

    with pytest.raises(ValueError, match="without a token"):
        await authorized_bind("0.0.0.0", auth=None, binder=binder)

    assert called is False


@pytest.mark.asyncio
async def test_authorized_bind_preserves_backend_result_and_error() -> None:
    result = object()
    bound_hosts: list[str] = []

    async def successful_binder(host: str) -> object:
        bound_hosts.append(host)
        return result

    assert await authorized_bind("127.0.0.1", auth=None, binder=successful_binder) is result
    assert bound_hosts == ["127.0.0.1"]

    error = RuntimeError("bind failed")

    async def failing_binder(_host: str) -> object:
        raise error

    with pytest.raises(RuntimeError) as exc_info:
        await authorized_bind("127.0.0.1", auth=None, binder=failing_binder)
    assert exc_info.value is error


# ── RequestLike adapters ─────────────────────────────────────────────


def test_from_websocket_adapter_reads_header_and_query() -> None:
    headers = _WsHeaders({"Authorization": "Bearer sekrit"})
    req = from_websocket(headers, "/voice?token=qtok")
    assert req.authorization_header == "Bearer sekrit"
    assert req.query_token == "qtok"


def test_from_websocket_adapter_handles_missing_credentials() -> None:
    req = from_websocket(_WsHeaders({}), "/voice")
    assert req.authorization_header is None
    assert req.query_token is None


@pytest.mark.parametrize(
    "values",
    [
        ["Bearer sekrit", "Bearer other"],
        ["Bearer other", "Bearer sekrit"],
        ["Bearer sekrit", "Bearer sekrit"],
    ],
)
def test_from_websocket_rejects_duplicate_authorization_headers_as_invalid(
    values: list[str],
) -> None:
    """A repeated ``Authorization`` header must yield a clean ``"invalid"``.

    ``websockets`` ``Headers.get`` raises ``MultipleValuesError`` on a repeated
    header, which used to escape the adapter and turn the handshake into an
    HTTP 500 / close 1011. Ambiguous credentials are denied even when one copy
    carries the valid token.
    """
    from websockets.datastructures import Headers

    headers = Headers([("Authorization", value) for value in values])
    req = from_websocket(headers, "/voice")
    result = BearerTokenAuth(token="sekrit").authorize(req)
    assert result.allowed is False
    assert result.reason == "invalid"


def test_from_websocket_reads_single_header_from_real_websockets_headers() -> None:
    from websockets.datastructures import Headers

    auth = BearerTokenAuth(token="sekrit")
    req = from_websocket(Headers([("Authorization", "Bearer sekrit")]), "/voice")
    assert req.authorization_header == "Bearer sekrit"
    assert auth.authorize(req).allowed is True
    missing = from_websocket(Headers(), "/voice")
    assert missing.authorization_header is None
    assert auth.authorize(missing).reason == "missing"


def test_from_websocket_treats_lookup_error_from_partial_mapping_as_invalid() -> None:
    class _RaisingHeaders:
        def get(self, _name: str) -> str | None:
            raise LookupError("Authorization")

    req = from_websocket(_RaisingHeaders(), "/voice")
    result = BearerTokenAuth(token="sekrit").authorize(req)
    assert result.allowed is False
    assert result.reason == "invalid"


@pytest.mark.parametrize("message_type", ["email", "http.client"])
def test_from_websocket_accepts_stdlib_message_headers(message_type: str) -> None:
    """Stdlib ``Message`` headers (``get_all`` returns ``None`` when absent) work.

    ``http.server`` hands request headers over as ``http.client.HTTPMessage``;
    an absent ``Authorization`` must stay a clean ``"missing"`` (with the query
    fallback intact), and present or repeated values behave like ``Headers``.
    """
    import email.message
    import http.client

    def make() -> email.message.Message:
        if message_type == "email":
            return email.message.Message()
        return http.client.HTTPMessage()

    auth = BearerTokenAuth(token="sekrit", allow_query_token=True)

    absent = from_websocket(make(), "/voice?token=sekrit")
    assert absent.authorization_header is None
    assert absent.query_token == "sekrit"
    assert auth.authorize(absent).allowed is True
    assert BearerTokenAuth(token="sekrit").authorize(from_websocket(make(), "/")).reason == (
        "missing"
    )

    single = make()
    single["Authorization"] = "Bearer sekrit"
    single_req = from_websocket(single, "/voice")
    assert single_req.authorization_header == "Bearer sekrit"
    assert auth.authorize(single_req).allowed is True

    repeated = make()
    repeated["Authorization"] = "Bearer sekrit"
    repeated["Authorization"] = "Bearer sekrit"
    result = auth.authorize(from_websocket(repeated, "/voice"))
    assert result.allowed is False
    assert result.reason == "invalid"


def test_from_websocket_adapter_handles_none_headers() -> None:
    req = from_websocket(None, "/voice?token=qtok")
    assert req.authorization_header is None
    assert req.query_token == "qtok"


def test_from_h3_headers_adapter_reads_bearer_and_query_token() -> None:
    req = from_h3_headers(
        [
            (b":method", b"CONNECT"),
            (b"authorization", b"Bearer sekrit"),
        ],
        "/easycat?token=qtok",
    )
    assert req.authorization_header == "Bearer sekrit"
    assert req.query_token == "qtok"


def test_from_h3_headers_adapter_rejects_non_ascii_without_decode_error() -> None:
    req = from_h3_headers([(b"authorization", b"Bearer \xff")], "/easycat")
    result = BearerTokenAuth(token="sekrit").authorize(req)
    assert result.allowed is False
    assert result.reason == "invalid"


def test_from_h3_headers_adapter_handles_malformed_path() -> None:
    req = from_h3_headers([], "//[malformed")
    assert req.authorization_header is None
    assert req.query_token is None


def test_from_aiohttp_adapter_handles_missing_attributes() -> None:
    # A partial/fake request must degrade to ``None`` rather than raise.
    req = from_aiohttp_request(object())
    assert req.authorization_header is None
    assert req.query_token is None


def test_websocket_adapter_drives_bearer_auth() -> None:
    auth = BearerTokenAuth(token="sekrit")
    req = from_websocket(_WsHeaders({"Authorization": "Bearer sekrit"}), "/voice")
    assert auth.authorize(req).allowed is True


def test_bearer_token_is_not_in_the_repr() -> None:
    assert "sekrit" not in repr(BearerTokenAuth(token="sekrit"))
