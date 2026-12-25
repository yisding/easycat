"""A server without a token answers no web page of another site.

Such a server listens on ``localhost``, and any page that the developer visits can connect to it.
"""

from __future__ import annotations

import pytest
import websockets

from easycat._internal.auth import (
    BearerTokenAuth,
    LocalPagesAuth,
    auth_for,
    from_aiohttp_request,
    from_h3_headers,
    from_websocket,
)
from easycat.server import BrowserServerConfig, WebSocketServerConfig
from easycat.transports import WebSocketTransport, WebSocketTransportConfig
from easycat.transports.webrtc import WebRTCTransport
from easycat.transports.webrtc_config import WebRTCTransportConfig
from tests.server._running_server import running_server
from tests.transports._webrtc_fakes import _install_fake_webrtc_modules

EVIL = "https://evil.example.com"
OFFER = {"sdp": "v=0\r\n", "type": "offer"}


class _Request:
    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers
        self.query: dict[str, str] = {}


@pytest.mark.parametrize(
    ("origin", "is_allowed"),
    [
        (None, True),  # a program that is no browser
        ("http://localhost:3000", True),
        ("https://127.0.0.1", True),
        ("http://[::1]:8080", True),
        (EVIL, False),
        # The name of an attacker that resolves to this computer.
        ("http://localhost.evil.example.com:8765", False),
        ("http://192.168.0.7:8765", False),
        # A page in a sandboxed frame of any site, and also a file that was opened in a browser.
        ("null", False),
        ("", False),
        ("http://user@localhost", False),
        ("http://localhost:port", False),
        ("chrome-extension://abc", False),
    ],
)
def test_every_server_reads_the_origin_in_the_same_way(
    origin: str | None, is_allowed: bool
) -> None:
    text = {} if origin is None else {"Origin": origin}
    raw = [] if origin is None else [(b"origin", origin.encode())]

    for request in (
        from_aiohttp_request(_Request(text)),
        from_websocket(websockets.Headers(text), "/ws"),
        from_h3_headers(raw, "/wt"),
    ):
        result = LocalPagesAuth().authorize(request)
        assert result.allowed is is_allowed
        assert result.reason == ("allowed" if is_allowed else "foreign_page")


def test_an_origin_that_is_sent_twice_is_refused() -> None:
    headers = websockets.Headers([("Origin", "http://localhost"), ("Origin", EVIL)])

    assert not LocalPagesAuth().authorize(from_websocket(headers, "/")).allowed


@pytest.mark.parametrize("allowed", ["https://app.example.com/", ["*"], (EVIL, "https://x.test")])
def test_a_setting_can_let_other_pages_in(allowed: object) -> None:
    config = BrowserServerConfig(cors_allowed_origins=allowed)  # type: ignore[arg-type]
    page = _Request({"Origin": EVIL if allowed != "https://app.example.com/" else allowed[:-1]})

    auth = config.auth()

    assert auth is not None
    assert auth.authorize(from_aiohttp_request(page)).allowed


def test_a_token_or_an_open_server_does_not_ask_for_the_page() -> None:
    assert isinstance(auth_for("s3cret"), BearerTokenAuth)
    assert auth_for("  ", unsafe_allow_no_auth=True) is None
    assert isinstance(auth_for("  "), LocalPagesAuth)
    assert WebSocketServerConfig(unsafe_allow_no_auth=True).auth() is None
    assert BrowserServerConfig(unsafe_allow_no_auth=True).auth() is None


@pytest.mark.integration_socket
async def test_the_websocket_server_refuses_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    async with running_server("websocket", monkeypatch) as server:
        with pytest.raises(websockets.InvalidStatus) as refused:
            await websockets.connect(server.ws_url, origin=EVIL)
        assert refused.value.response.status_code == 403
        assert b"EASYCAT_SERVE_TOKEN" in refused.value.response.body
        assert server.sessions == []
        assert server.gate.rejected_total == 1

        async with websockets.connect(server.ws_url, origin="http://localhost:3000"):
            assert len(server.sessions) == 1


@pytest.mark.integration_socket
async def test_the_websocket_server_with_a_token_accepts_every_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        running_server("websocket", monkeypatch, token="sekrit", allow_query_token=True) as server,
        websockets.connect(f"{server.ws_url}?token=sekrit", origin=EVIL),
    ):
        assert len(server.sessions) == 1


@pytest.mark.integration_socket
async def test_the_browser_server_refuses_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    _install_fake_webrtc_modules(monkeypatch)
    friend = "https://app.example.com"
    async with (
        running_server("browser", monkeypatch, cors_allowed_origins=friend) as server,
        aiohttp.ClientSession() as client,
    ):
        for method, path in (
            ("POST", "/offer"),
            ("POST", "/stats"),
            ("GET", "/config"),
            ("GET", "/metrics"),
        ):
            url = server.http_url + path
            # Text needs no preflight request, so a browser would send this one at once.
            headers = {"Origin": EVIL, "Content-Type": "text/plain"}
            async with client.request(method, url, data="{}", headers=headers) as response:
                assert (path, response.status) == (path, 403)
                assert "Access-Control-Allow-Origin" not in response.headers
        assert server.sessions == []

        for page in (friend, server.http_url):
            url = f"{server.http_url}/offer"
            async with client.post(url, json=OFFER, headers={"Origin": page}) as response:
                assert response.status == 200
                assert response.headers["Access-Control-Allow-Origin"] == page
        assert len(server.sessions) == 2


@pytest.mark.integration_socket
async def test_a_browser_server_with_a_token_accepts_every_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    _install_fake_webrtc_modules(monkeypatch)
    headers = {"Origin": EVIL, "Authorization": "Bearer sekrit"}
    async with (
        running_server("browser", monkeypatch, token="sekrit") as server,
        aiohttp.ClientSession() as client,
        client.post(f"{server.http_url}/offer", json=OFFER, headers=headers) as response,
    ):
        assert response.status == 200


@pytest.mark.integration_socket
async def test_the_websocket_transport_refuses_the_page(unused_tcp_port: int) -> None:
    transport = WebSocketTransport(WebSocketTransportConfig(port=unused_tcp_port))
    await transport.connect()
    try:
        url = f"ws://127.0.0.1:{unused_tcp_port}"
        with pytest.raises(websockets.InvalidStatus) as refused:
            await websockets.connect(url, origin=EVIL)
        assert refused.value.response.status_code == 403
        async with websockets.connect(url) as client:
            assert await client.recv()
    finally:
        await transport.disconnect()


async def test_the_websocket_transport_is_not_public_by_accident() -> None:
    transport = WebSocketTransport(WebSocketTransportConfig(host="0.0.0.0"))

    with pytest.raises(ValueError, match="unsafe_allow_no_auth=True"):
        await transport.connect()

    assert not transport.is_connected


@pytest.mark.integration_socket
@pytest.mark.parametrize(
    ("token", "headers", "status"),
    [
        (None, {}, 400),
        (None, {"Origin": EVIL}, 403),
        ("sekrit", {}, 401),
        ("sekrit", {"Authorization": "Bearer wrong"}, 401),
        # The offer is checked next: this one has no body.
        ("sekrit", {"Authorization": "Bearer sekrit", "Origin": EVIL}, 400),
    ],
    ids=["open", "open-foreign-page", "no-token", "wrong-token", "token"],
)
async def test_an_offer_to_the_webrtc_transport(
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port: int,
    token: str | None,
    headers: dict[str, str],
    status: int,
) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    _install_fake_webrtc_modules(monkeypatch)
    transport = WebRTCTransport(WebRTCTransportConfig(port=unused_tcp_port, auth_token=token))
    await transport.connect()
    try:
        async with (
            aiohttp.ClientSession() as client,
            client.post(f"http://127.0.0.1:{unused_tcp_port}/offer", headers=headers) as response,
        ):
            assert response.status == status
    finally:
        await transport.disconnect()
