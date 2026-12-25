"""Shutdown of a live WebSocket server: what a connected caller experiences.

A real client talks to a real server. The browser and phone servers drain through
the same :class:`~easycat.server.CapacityGate`; their listener teardown has its
own tests in ``tests/transports`` and ``tests/telephony``.
"""

from __future__ import annotations

import asyncio

import pytest
import websockets

from easycat._launch.places import server_for
from easycat.app import VoiceApp
from easycat.server import BrowserServerConfig, WebSocketServerConfig
from easycat.server.config import ServerConfig
from easycat.server.session_manager import SessionManager
from easycat.session import Session
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD
from easycat.transports import WebSocketConnectionTransport
from tests.server._running_server import FakeSession, running_server, wait_until

pytestmark = pytest.mark.integration_socket


class _GuardedSession:
    """A session-like stub that replicates the real ``Session._stopping`` guard.

    Mirrors ``easycat.session._session.Session.stop`` exactly where it matters:
    once a graceful ``stop`` is in progress, a later ``stop(force=True)`` returns
    immediately as a NO-OP (the ``if self._stopping: return`` early-out). A
    graceful stop here hangs forever — the regression scenario from the review
    where a force-escalation could never preempt an in-progress graceful stop, so
    shutdown deadlocked. The drain must finish and leave the handler task done
    WITHOUT relying on force preempting an already graceful-started stop.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.graceful_started = asyncio.Event()
        self.teardown_completed = asyncio.Event()
        self.force_path_ran = False
        self._stopping = False
        self._closed = False
        self._release = asyncio.Event()

    async def start(self) -> None:
        self.started.set()

    async def stop(self, *, force: bool = False) -> None:
        if self._closed or self._stopping:
            # The real guard: a force call after an in-progress graceful stop is
            # a no-op. The force path is therefore never reached here.
            return
        self._stopping = True
        try:
            if force:
                self.force_path_ran = True
            else:
                self.graceful_started.set()
                # Graceful teardown hangs until the drain cancels this coroutine.
                await self._release.wait()
            self._closed = True
            self.teardown_completed.set()
        finally:
            self._stopping = False


class _HangEvenInForceSession:
    """A session whose graceful AND forced stop both hang until ``release``.

    ``force_shutdown_timeout_s`` bounds the forced phase, so even a session that
    resists force-stop cannot block teardown past roughly that long.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.graceful_started = asyncio.Event()
        self.force_started = asyncio.Event()
        self._released = asyncio.Event()

    async def start(self) -> None:
        self.started.set()

    async def stop(self, *, force: bool = False) -> None:
        if force:
            self.force_started.set()
        else:
            self.graceful_started.set()
        await self._released.wait()  # hangs in BOTH paths

    def release(self) -> None:
        self._released.set()


async def test_a_client_learns_that_its_session_did_not_start() -> None:
    """1000 would say that the conversation was over."""

    class NoSTT(ScriptedSTT):
        async def warmup(self) -> None:
            raise ConnectionError("no speech to text today")

    app = VoiceApp(ScriptedAgent, stt=NoSTT, tts=ScriptedTTS, vad=ScriptedVAD)
    served: list[Session] = []

    async def serve(connection: websockets.ServerConnection) -> None:
        served.append(app.session(WebSocketConnectionTransport(connection)))
        await SessionManager().run(served[0])

    async with websockets.serve(serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
            await asyncio.wait_for(client.wait_closed(), 2)

    assert client.close_code == 1011
    assert served[0]._closed


async def test_a_caller_who_leaves_takes_a_session_that_needs_force_along(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Otherwise its tasks and its audio would stay until the server stops."""
    async with running_server(
        "websocket", monkeypatch, session_factory=lambda: FakeSession(needs_force=True)
    ) as server:
        async with websockets.connect(server.ws_url):
            await wait_until(lambda: server.gate.active_count == 1)

        await wait_until(lambda: server.sessions[0].stopped.is_set())
        await wait_until(lambda: server.gate.reserved_count == 0)
        await server.stop()


async def test_graceful_stop_drains_active_session_without_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        running_server("websocket", monkeypatch, drain_timeout_s=2.0) as server,
        websockets.connect(server.ws_url) as client,
    ):
        await wait_until(lambda: server.gate.active_count == 1)
        await server.stop()
        await asyncio.wait_for(client.wait_closed(), timeout=2)

        assert server.sessions[0].stopped.is_set()
        assert not server.sessions[0].force_stopped.is_set()


async def test_websocket_stays_open_until_the_graceful_stop_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller hears the reply that a graceful ``session.stop()`` lets finish."""

    class _FinishesItsReply(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.stopping = asyncio.Event()
            self.reply_heard = asyncio.Event()

        async def stop(self, *, force: bool = False) -> None:
            self.stopping.set()
            await self.reply_heard.wait()
            await super().stop(force=force)

    async with (
        running_server("websocket", monkeypatch, session_factory=_FinishesItsReply) as server,
        websockets.connect(server.ws_url) as client,
    ):
        await wait_until(lambda: server.gate.active_count == 1)
        session = server.sessions[0]
        server.stop_event.set()
        await asyncio.wait_for(session.stopping.wait(), timeout=2)
        # A round trip proves that the connection still works.
        await asyncio.wait_for(await client.ping(), timeout=2)

        session.reply_heard.set()
        await asyncio.wait_for(client.wait_closed(), timeout=2)
        await server.stop()
        assert client.close_code == 1001
        assert not session.force_stopped.is_set()


async def test_hung_session_is_force_escalated_after_drain_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A session whose graceful stop hangs must be force-stopped after the (small)
    # drain timeout so teardown cannot block forever.
    async with (
        running_server(
            "websocket",
            monkeypatch,
            session_factory=lambda: FakeSession(hang_until_force=True),
            drain_timeout_s=0.2,
        ) as server,
        websockets.connect(server.ws_url),
    ):
        await wait_until(lambda: server.gate.active_count == 1)
        await server.stop()
        assert server.sessions[0].force_stopped.is_set()


async def test_hung_guarded_session_does_not_deadlock_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with (
        running_server(
            "websocket", monkeypatch, session_factory=_GuardedSession, drain_timeout_s=0.2
        ) as server,
        websockets.connect(server.ws_url),
    ):
        await wait_until(lambda: server.gate.active_count == 1)
        await server.stop()
        session = server.sessions[0]
        # The drain started the graceful stop and, on timeout, cancelled it before
        # entering the force path after the guard cleared.
        assert session.graceful_started.is_set()
        assert session.force_path_ran is True
        assert session.teardown_completed.is_set()
        assert server.gate.reserved_count == 0


async def test_session_hung_even_in_force_does_not_block_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with (
        running_server(
            "websocket",
            monkeypatch,
            session_factory=_HangEvenInForceSession,
            drain_timeout_s=0.1,
            force_shutdown_timeout_s=0.2,
        ) as server,
        websockets.connect(server.ws_url),
    ):
        await wait_until(lambda: server.gate.active_count == 1)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await server.stop()
        assert loop.time() - started < 3.0
        assert "WebSocket sessions did not close within force timeout" in caplog.text
        session = server.sessions[0]
        assert session.graceful_started.is_set()
        assert session.force_started.is_set()
        # Let the abandoned stop finish, so that it does not outlive the test.
        session.release()
        await asyncio.sleep(0.05)


async def test_start_draining_rejects_new_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    async with running_server("websocket", monkeypatch) as server:
        server.gate.start_draining()
        async with websockets.connect(server.ws_url) as client:
            await asyncio.wait_for(client.wait_closed(), timeout=2)
            assert client.close_code == 1013
            assert client.close_reason == "Server is draining"
        assert server.sessions == []
        assert server.gate.rejected_total == 1


async def test_a_caller_over_the_limit_is_turned_away_and_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running_server("websocket", monkeypatch, max_sessions=1) as server:
        async with websockets.connect(server.ws_url) as first:
            await wait_until(lambda: server.gate.active_count == 1)
            async with websockets.connect(server.ws_url) as extra:
                await asyncio.wait_for(extra.wait_closed(), timeout=2)
                assert extra.close_code == 1013
                assert extra.close_reason == "Server is at the configured session limit"
            assert len(server.sessions) == 1
            assert server.gate.rejected_total == 1
            await first.close()
        # The slot is free again once the first caller has left.
        await wait_until(lambda: server.gate.reserved_count == 0)
        async with websockets.connect(server.ws_url):
            await wait_until(lambda: len(server.sessions) == 2)


async def test_a_caller_without_a_valid_token_is_refused_and_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async with running_server("websocket", monkeypatch, token="sekrit") as server:
        for headers in (
            [],
            [("Authorization", "Bearer wrong")],
            # ``Headers.get`` raises on a repeated header; that must stay a 401.
            [("Authorization", "Bearer sekrit"), ("Authorization", "Bearer other")],
        ):
            with pytest.raises(websockets.InvalidStatus) as refused:
                async with websockets.connect(server.ws_url, additional_headers=headers):
                    pass
            assert refused.value.response.status_code == 401
        assert server.sessions == []
        assert server.gate.rejected_total == 3
        assert "connection handler failed" not in caplog.text

        async with websockets.connect(
            server.ws_url, additional_headers={"Authorization": "Bearer sekrit"}
        ):
            await wait_until(lambda: server.gate.active_count == 1)


@pytest.mark.parametrize(
    "config",
    [WebSocketServerConfig(host="0.0.0.0", port=0), BrowserServerConfig(host="0.0.0.0", port=0)],
    ids=["websocket", "browser"],
)
async def test_a_public_bind_without_a_token_is_refused(
    config: ServerConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    server = server_for(config)

    with pytest.raises(ValueError, match="unsafe_allow_no_auth") as refused:
        await asyncio.wait_for(
            server.serve(VoiceApp(agent=None), config, stop=asyncio.Event()), timeout=5
        )
    assert "0.0.0.0" in str(refused.value)
