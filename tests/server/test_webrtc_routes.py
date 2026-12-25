"""Tests for the browser server's signaling routes.

The first half checks the config, stats, CORS and root handlers of
:class:`WebRTCRoutes` on an in-process aiohttp app; they run without any
:class:`WebRTCTransport`. The second half posts offers to a running browser server
with a faked aiortc layer: one isolated session per offer, token checks, capacity,
draining and shutdown.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from collections.abc import AsyncIterator

import pytest

from easycat.server import BearerTokenAuth, CapacityGate
from easycat.server.browser import WebRTCRoutes
from easycat.server.session_manager import SessionManager
from easycat.transports.webrtc import ICEServer, WebRTCTransportConfig
from tests.server._running_server import FakeSession, running_server, wait_until
from tests.transports._webrtc_fakes import _install_fake_webrtc_modules

_HAS_AIOHTTP = importlib.util.find_spec("aiohttp") is not None

pytestmark = pytest.mark.skipif(not _HAS_AIOHTTP, reason="aiohttp not installed")


class _FakeSession:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()

    async def start(self) -> None:
        self.started.set()

    async def stop(self, *args: object, **kwargs: object) -> None:
        self.stopped.set()


def _make_routes(
    config: WebRTCTransportConfig,
    *,
    auth: BearerTokenAuth | None = None,
    max_sessions: int = 64,
    sessions: list[_FakeSession] | None = None,
) -> WebRTCRoutes:
    """Build a standalone :class:`WebRTCRoutes` over a fresh gate + manager."""
    gate: CapacityGate[int] = CapacityGate(max_sessions)
    manager: SessionManager[int] = SessionManager()

    def factory(_transport: object) -> _FakeSession:
        session = _FakeSession()
        if sessions is not None:
            sessions.append(session)
        return session

    return WebRTCRoutes(
        config,
        auth=auth,
        open_session=factory,
        gate=gate,
        manager=manager,
    )


# ── Decoupling unit tests (no WebRTCTransport instance, no socket) ───────


async def _aiohttp_app_with_routes(routes: WebRTCRoutes) -> object:
    from aiohttp import web

    app = web.Application()
    routes.register(app, web=web)
    return app


@pytest.mark.integration_socket
async def test_config_handler_runs_without_a_transport_instance() -> None:
    # The decoupling assertion: ``handle_config`` answers with no
    # ``WebRTCTransport`` instance anywhere — it reads only the config.
    from aiohttp.test_utils import TestClient, TestServer

    routes = _make_routes(
        WebRTCTransportConfig(
            static_dir=None,
            ice_servers=[
                ICEServer(
                    urls=["stun:stun.example.com:3478", "turn:turn.example.com:3478"],
                    username="user",
                    credential="pass",
                ),
            ],
        )
    )
    app = await _aiohttp_app_with_routes(routes)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/config")
        assert resp.status == 200
        data = await resp.json()
    assert "iceServers" in data
    # Hidden TURN URLs are omitted rather than producing an invalid browser
    # RTCIceServer; a STUN URL in the same configured entry remains public.
    assert data["iceServers"] == [{"urls": ["stun:stun.example.com:3478"]}]


def test_public_ice_config_filters_incomplete_turn_but_server_config_keeps_it() -> None:
    routes = _make_routes(
        WebRTCTransportConfig(
            static_dir=None,
            ice_servers=[
                ICEServer(urls="turn:missing-user.example.com", credential="pass"),
                ICEServer(urls="turns:missing-credential.example.com", username="user"),
                ICEServer(
                    urls=["stun:stun.example.com", "turn:turn.example.com"],
                    username="user",
                    credential="pass",
                ),
            ],
        )
    )

    signaling = routes._signaling()
    assert signaling.ice_servers_as_dicts(include_credentials=True) == [
        {"urls": ["turn:missing-user.example.com"], "credential": "pass"},
        {"urls": ["turns:missing-credential.example.com"], "username": "user"},
        {
            "urls": ["stun:stun.example.com", "turn:turn.example.com"],
            "username": "user",
            "credential": "pass",
        },
    ]
    assert signaling.ice_servers_as_dicts(
        include_credentials=True,
        browser_safe=True,
    ) == [
        {
            "urls": ["stun:stun.example.com", "turn:turn.example.com"],
            "username": "user",
            "credential": "pass",
        },
    ]


@pytest.mark.integration_socket
async def test_stats_handler_sanitizes_without_a_transport_instance(tmp_path: object) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    stats_path = f"{tmp_path}/webrtc-stats.jsonl"
    routes = _make_routes(WebRTCTransportConfig(static_dir=None, stats_path=stats_path))
    app = await _aiohttp_app_with_routes(routes)
    async with TestClient(TestServer(app)) as client:
        # Same-origin loopback validation request authorizes the unauthenticated
        # stats write.
        host = client.host
        port = client.port
        resp = await client.post(
            "/stats",
            json={
                "kind": "webrtc_client_stats",
                "label": "first_received_audio",
                "local_candidate_ip": "192.168.1.20",
                "candidate_pair": {
                    "state": "succeeded",
                    "current_round_trip_time_ms": 12.5,
                    "local_candidate_id": "candidate-secret",
                },
            },
            headers={"Origin": f"http://{host}:{port}"},
        )
        assert resp.status == 200
    from pathlib import Path

    line = Path(stats_path).read_text(encoding="utf-8").strip()
    payload = json.loads(line)
    assert payload["label"] == "first_received_audio"
    assert payload["candidate_pair"] == {
        "current_round_trip_time_ms": 12.5,
        "state": "succeeded",
    }
    assert "candidate-secret" not in line
    assert "192.168.1.20" not in line


@pytest.mark.integration_socket
async def test_stats_handler_enforces_record_limit_via_in_memory_counter(
    tmp_path: object,
) -> None:
    from pathlib import Path

    from aiohttp.test_utils import TestClient, TestServer

    stats_path = f"{tmp_path}/webrtc-stats.jsonl"
    routes = _make_routes(
        WebRTCTransportConfig(static_dir=None, stats_path=stats_path, stats_max_records=2)
    )
    app = await _aiohttp_app_with_routes(routes)
    async with TestClient(TestServer(app)) as client:
        origin = f"http://{client.host}:{client.port}"

        async def _post() -> int:
            resp = await client.post(
                "/stats",
                json={"kind": "webrtc_client_stats", "schema_version": 1},
                headers={"Origin": origin},
            )
            return resp.status

        assert await _post() == 200
        assert await _post() == 200
        over_limit = await client.post(
            "/stats",
            json={"kind": "webrtc_client_stats", "schema_version": 1},
            headers={"Origin": origin},
        )
        assert over_limit.status == 429
        assert "record limit exceeded" in await over_limit.text()

    lines = Path(stats_path).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


@pytest.mark.integration_socket
async def test_cors_preflight_handler_runs_without_a_transport_instance() -> None:
    from aiohttp.test_utils import TestClient, TestServer

    origin = "https://app.example.com"
    routes = _make_routes(WebRTCTransportConfig(static_dir=None, cors_allowed_origins=(origin,)))
    app = await _aiohttp_app_with_routes(routes)
    async with TestClient(TestServer(app)) as client:
        resp = await client.options(
            "/config",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )
        assert resp.status == 200
        assert resp.headers["Access-Control-Allow-Origin"] == origin
        assert "GET" in resp.headers["Access-Control-Allow-Methods"]


@pytest.mark.integration_socket
async def test_root_redirect_preserves_sanitized_flat_base(
    tmp_path: object,
) -> None:
    # A clean same-origin ``?webrtc=/proxy`` (e.g. a reverse-proxy path prefix)
    # must be PRESERVED — dropping it would break ``/proxy/offer`` routing.
    from pathlib import Path

    from aiohttp.test_utils import TestClient, TestServer

    static_dir = Path(str(tmp_path))
    (static_dir / "webrtc_client.html").write_text("<html></html>", encoding="utf-8")
    routes = _make_routes(WebRTCTransportConfig(static_dir=str(static_dir)))
    app = await _aiohttp_app_with_routes(routes)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(
            "/?webrtc=/proxy/&token=sekrit&view=compact",
            allow_redirects=False,
        )
        assert resp.status == 302
        location = resp.headers["Location"]

    # Trailing slash trimmed; same-origin prefix and non-secret state kept;
    # the query token is dropped.
    assert location == "/webrtc_client.html?view=compact&webrtc=/proxy"


@pytest.mark.integration_socket
@pytest.mark.parametrize(
    "raw",
    [
        "/../x",  # path traversal
        "//evil.test",  # protocol-relative (cross-origin)
        "https://evil.test",  # absolute cross-origin URL
        "evil",  # not absolute path
        "/a/../b",  # mid-path traversal
        r"/\evil.test",  # backslash host trick
    ],
)
async def test_root_redirect_rejects_unsafe_flat_base(
    tmp_path: object,
    raw: str,
) -> None:
    # A non-same-origin / traversal ``?webrtc=`` value is dropped: the redirect
    # then carries NO ``webrtc`` param at all.
    from pathlib import Path
    from urllib.parse import urlencode

    from aiohttp.test_utils import TestClient, TestServer

    static_dir = Path(str(tmp_path))
    (static_dir / "webrtc_client.html").write_text("<html></html>", encoding="utf-8")
    routes = _make_routes(WebRTCTransportConfig(static_dir=str(static_dir)))
    app = await _aiohttp_app_with_routes(routes)
    query = urlencode({"webrtc": raw, "token": "sekrit", "view": "compact"})
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(f"/?{query}", allow_redirects=False)
        assert resp.status == 302
        location = resp.headers["Location"]

    assert "webrtc=" not in location
    assert location == "/webrtc_client.html?view=compact"


# ── Offers against a running browser server ──────────────────────────────


@pytest.fixture
def fake_webrtc(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_webrtc_modules(monkeypatch)


@pytest.fixture
async def client() -> AsyncIterator[object]:
    import aiohttp

    async with aiohttp.ClientSession() as session:
        yield session


_OFFER_BODY = {"sdp": "v=0\r\n", "type": "offer"}
_BEARER = {"Authorization": "Bearer sekrit"}


@pytest.mark.integration_socket
async def test_offer_returns_answer_and_one_session_per_offer(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The fake peers never close themselves, so shutdown has to stop the sessions.
    async with running_server("browser", monkeypatch) as server:
        for _ in range(2):
            async with client.post(f"{server.http_url}/offer", json=_OFFER_BODY) as resp:
                assert resp.status == 200
                assert await resp.json() == {"sdp": "fake-answer", "type": "answer"}
        first, second = server.connections
        assert first is not second
        assert [t.offer_request.path for t in (first, second)] == ["/offer", "/offer"]
        assert all(session.started.is_set() for session in server.sessions)

        await server.stop()
        assert all(session.stopped.is_set() for session in server.sessions)


@pytest.mark.integration_socket
async def test_config_exposes_the_default_stun_server(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        running_server("browser", monkeypatch) as server,
        client.get(f"{server.http_url}/config") as resp,
    ):
        assert resp.status == 200
        # The default is a single public STUN server, URL only.
        assert await resp.json() == {"iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]}


@pytest.mark.integration_socket
async def test_same_origin_stats_are_accepted(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        running_server("browser", monkeypatch) as server,
        client.post(
            f"{server.http_url}/stats",
            json={"kind": "webrtc_client_stats", "sequence": 1},
            headers={"Origin": server.http_url},
        ) as resp,
    ):
        assert resp.status == 200
        assert await resp.json() == {"status": "ok"}


@pytest.mark.integration_socket
async def test_an_offer_needs_the_bearer_token(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server("browser", monkeypatch, token="sekrit") as server:
        url = f"{server.http_url}/offer"
        async with client.post(url, json=_OFFER_BODY) as resp:
            assert resp.status == 401
        async with client.post(url, json=_OFFER_BODY, headers=_BEARER) as resp:
            assert resp.status == 200


@pytest.mark.integration_socket
@pytest.mark.parametrize(("allow_query_token", "status"), [(False, 401), (True, 200)])
async def test_a_query_token_needs_the_opt_in(
    fake_webrtc: None,
    client: object,
    monkeypatch: pytest.MonkeyPatch,
    *,
    allow_query_token: bool,
    status: int,
) -> None:
    async with (
        running_server(
            "browser", monkeypatch, token="sekrit", allow_query_token=allow_query_token
        ) as server,
        client.post(f"{server.http_url}/offer?token=sekrit", json=_OFFER_BODY) as resp,
    ):
        assert resp.status == status


@pytest.mark.integration_socket
async def test_an_offer_over_the_limit_is_refused(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server("browser", monkeypatch, max_sessions=1) as server:
        url = f"{server.http_url}/offer"
        async with client.post(url, json=_OFFER_BODY) as resp:
            assert resp.status == 200
        assert server.gate.reserved_count == 1
        async with client.post(url, json=_OFFER_BODY) as resp:
            assert resp.status == 503
            assert "session limit" in (await resp.json())["error"]
        assert server.gate.rejected_total == 1


@pytest.mark.integration_socket
async def test_draining_rejects_new_offers(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server("browser", monkeypatch) as server:
        server.gate.start_draining()
        async with client.post(f"{server.http_url}/offer", json=_OFFER_BODY) as resp:
            assert resp.status == 503
            assert "shutting down" in (await resp.json())["error"]


@pytest.mark.integration_socket
async def test_an_offer_that_is_still_starting_at_shutdown_is_refused(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SlowSession(FakeSession):
        async def start(self) -> None:
            server.gate.start_draining()
            await super().start()

    async with running_server("browser", monkeypatch, session_factory=SlowSession) as server:
        async with client.post(f"{server.http_url}/offer", json=_OFFER_BODY) as resp:
            assert resp.status == 503
            assert "shutting down" in (await resp.json())["error"]
        assert server.sessions[0].stopped.is_set()
        assert server.gate.reserved_count == 0
        assert server.gate.rejected_total == 1


@pytest.mark.integration_socket
async def test_refused_offers_are_counted(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server("browser", monkeypatch, token="sekrit") as server:
        url = f"{server.http_url}/offer"
        async with client.post(url, json=_OFFER_BODY) as resp:
            assert resp.status == 401
        assert server.gate.rejected_total == 1
        server.gate.start_draining()
        async with client.post(url, json=_OFFER_BODY, headers=_BEARER) as resp:
            assert resp.status == 503
        assert server.gate.rejected_total == 2


@pytest.mark.integration_socket
async def test_shutdown_stops_a_live_browser_session(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server("browser", monkeypatch) as server:
        async with client.post(f"{server.http_url}/offer", json=_OFFER_BODY) as resp:
            assert resp.status == 200
        await wait_until(lambda: server.gate.active_count == 1)

        await server.stop()

        assert server.sessions[0].stopped.is_set()
        assert server.gate.reserved_count == 0


@pytest.mark.integration_socket
async def test_a_browser_that_leaves_takes_a_session_that_needs_force_along(
    fake_webrtc: None, client: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise its place would stay taken until the server stops."""
    async with running_server(
        "browser", monkeypatch, session_factory=lambda: FakeSession(needs_force=True)
    ) as server:
        async with client.post(f"{server.http_url}/offer", json=_OFFER_BODY) as resp:
            assert resp.status == 200
        await wait_until(lambda: server.gate.active_count == 1)

        await server.connections[0].disconnect()

        await wait_until(lambda: server.sessions[0].stopped.is_set())
        await wait_until(lambda: server.gate.reserved_count == 0)
        assert server.gate.active_count == 0
