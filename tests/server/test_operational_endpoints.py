"""``/health/live``, ``/health/ready`` and ``/metrics`` on every server with HTTP.

Each test runs a real server on loopback and reads its endpoints the way a probe
or a scraper does.
"""

from __future__ import annotations

import signal
from typing import Any

import pytest

from tests.server._running_server import SERVER_KINDS, RunningServer, running_server, wait_until

aiohttp = pytest.importorskip("aiohttp")

pytestmark = pytest.mark.integration_socket

TOKEN = "sk-live-secret-token-abcdef1234567890"
every_server = pytest.mark.parametrize("kind", SERVER_KINDS)


async def _get(
    server: RunningServer, path: str, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    async with (
        aiohttp.ClientSession() as client,
        client.get(f"{server.http_url}{path}", headers=headers) as response,
    ):
        assert response.content_type == "application/json"
        return response.status, await response.json()


@every_server
async def test_an_idle_server_is_live_and_ready(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server(kind, monkeypatch) as server:
        assert await _get(server, "/health/live") == (200, {"status": "ok"})
        assert await _get(server, "/health/ready") == (200, {"status": "ok"})


@every_server
async def test_a_full_server_is_live_but_not_ready(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server(kind, monkeypatch, max_sessions=1) as server:
        assert server.gate.try_acquire()
        not_ready = {"status": "not_ready", "reasons": ["at_capacity"]}
        assert await _get(server, "/health/ready") == (503, not_ready)
        assert await _get(server, "/health/live") == (200, {"status": "ok"})

        server.gate.release()
        assert await _get(server, "/health/ready") == (200, {"status": "ok"})


@every_server
async def test_a_draining_server_is_live_but_not_ready(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server(kind, monkeypatch) as server:
        server.gate.start_draining()
        not_ready = {"status": "not_ready", "reasons": ["draining"]}
        assert await _get(server, "/health/ready") == (503, not_ready)
        assert await _get(server, "/health/live") == (200, {"status": "ok"})


@every_server
async def test_health_needs_no_token_and_metrics_does(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server(kind, monkeypatch, token=TOKEN) as server:
        assert (await _get(server, "/health/live"))[0] == 200
        assert (await _get(server, "/health/ready"))[0] == 200

        refused = (401, {"error": "Missing or invalid bearer token"})
        assert await _get(server, "/metrics") == refused
        wrong = {"Authorization": "Bearer wrong-token"}
        assert await _get(server, "/metrics", wrong) == refused
        # A token in the URL would end up in access logs.
        assert await _get(server, f"/metrics?token={TOKEN}") == refused

        right = {"Authorization": f"Bearer {TOKEN}"}
        status, body = await _get(server, "/metrics", right)
        assert status == 200
        assert TOKEN not in str(body)


@pytest.mark.parametrize("kind", ["twilio", "telnyx"])
async def test_metrics_next_to_a_public_webhook_need_a_token(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server(kind, monkeypatch, http_host="0.0.0.0") as server:
        assert (await _get(server, "/health/ready"))[0] == 200
        assert (await _get(server, "/metrics"))[0] == 401


@every_server
async def test_metrics_report_the_live_counts(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async with running_server(kind, monkeypatch, max_sessions=1) as server:
        assert await _get(server, "/metrics") == (
            200,
            {
                "active_sessions": 0,
                "max_sessions": 1,
                "draining": False,
                "requests_total": 0,
                "sessions_rejected_total": 0,
            },
        )

        assert server.gate.try_acquire()
        assert not server.gate.try_acquire()
        server.gate.start_draining()
        assert await _get(server, "/metrics") == (
            200,
            {
                "active_sessions": 1,
                "max_sessions": 1,
                "draining": True,
                "requests_total": 1,
                "sessions_rejected_total": 1,
            },
        )


@pytest.mark.parametrize(
    ("kind", "path"), [("browser", "/offer"), ("twilio", "/twiml"), ("telnyx", "/telnyx")]
)
async def test_metrics_count_every_http_request(
    kind: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running_server(kind, monkeypatch) as server:
        async with aiohttp.ClientSession() as client:
            for url in (path, "/no-such-page"):
                async with client.post(f"{server.http_url}{url}", data=b"") as response:
                    assert response.status >= 400

        assert (await _get(server, "/metrics"))[1]["requests_total"] == 2


@every_server
async def test_sigterm_drains_and_closes_the_listener(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = signal.getsignal(signal.SIGTERM)
    async with running_server(kind, monkeypatch, stop_on_signal=True) as server:
        # Without the server's handler the signal would end the test process.
        await wait_until(lambda: signal.getsignal(signal.SIGTERM) is not before)
        signal.raise_signal(signal.SIGTERM)
        await wait_until(server.task.done, timeout=5)
        await server.task

        assert server.gate.is_draining
        with pytest.raises(aiohttp.ClientConnectorError):
            await _get(server, "/health/live")


@pytest.mark.parametrize(
    ("http_host", "token", "allowed"),
    [
        ("127.0.0.1", None, True),
        ("0.0.0.0", None, False),
        ("0.0.0.0", "   ", False),
        ("0.0.0.0", TOKEN, False),
        ("127.0.0.1", TOKEN, False),
    ],
)
def test_phone_metrics_are_open_only_on_loopback_without_a_token(
    http_host: str, token: str | None, *, allowed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from easycat._internal.auth import from_websocket
    from easycat.telephony._voice_server import _metrics_auth

    if token is None:
        monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    else:
        monkeypatch.setenv("EASYCAT_SERVE_TOKEN", token)

    auth = _metrics_auth(http_host)

    assert (auth is None or auth.authorize(from_websocket({}, "/metrics")).allowed) is allowed
