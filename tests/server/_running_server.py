"""Run each server kind on loopback ports, the way an application starts it."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from easycat.server import CapacityGate, serve_webrtc_config_sessions, serve_websocket_sessions
from easycat.telephony import _voice_server as phone_server
from easycat.telephony.telnyx_server import TelnyxVoiceServerConfig, serve_telnyx_voice_app
from easycat.telephony.twilio_server import TwilioVoiceServerConfig, serve_twilio_voice_app
from easycat.transports import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketSessionServerConfig

SERVER_KINDS = ("browser", "websocket", "twilio", "telnyx")
STREAM_URL = "wss://example.invalid/media"


class FakeSession:
    """A session whose graceful ``stop`` can be told to hang until it is forced."""

    def __init__(self, *, hang_until_force: bool = False) -> None:
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.force_stopped = asyncio.Event()
        self._hang_until_force = hang_until_force

    async def start(self) -> None:
        self.started.set()

    async def stop(self, *, force: bool = False) -> None:
        if force:
            self.force_stopped.set()
        elif self._hang_until_force:
            await self.force_stopped.wait()
        self.stopped.set()


@dataclass
class RunningServer:
    """One serving process: where it answers HTTP, and its capacity gate."""

    port: int
    gate: CapacityGate[Any]
    task: asyncio.Task[None]
    stop_event: asyncio.Event
    # What the server handed to the session factory, and what the factory returned.
    connections: list[Any] = field(default_factory=list)
    sessions: list[Any] = field(default_factory=list)

    @property
    def http_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws_url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    async def stop(self) -> None:
        """Signal shutdown and wait for the server to return, raising its error."""
        self.stop_event.set()
        await asyncio.wait_for(self.task, timeout=5)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _serve(
    kind: str,
    port: int,
    factory: Callable[[Any], Any],
    stop_event: asyncio.Event | None,
    *,
    token: str | None,
    allow_query_token: bool,
    **settings: Any,
) -> Coroutine[Any, Any, None]:
    if kind == "browser":
        return serve_webrtc_config_sessions(
            factory,
            WebRTCTransportConfig(
                host="127.0.0.1",
                port=port,
                auth_token=token,
                allow_query_token=allow_query_token,
                max_sessions=settings.pop("max_sessions"),
            ),
            stop_event=stop_event,
            runtime_feedback=False,
            announce=False,
            **settings,
        )
    if kind == "websocket":
        return serve_websocket_sessions(
            factory,
            WebSocketSessionServerConfig(
                host="127.0.0.1", port=port, auth_token=token, **settings
            ),
            stop_event=stop_event,
            runtime_feedback=False,
            announce=False,
            allow_query_token=allow_query_token,
        )
    listeners: dict[str, Any] = {
        "host": "127.0.0.1",
        "media_port": _free_port(),
        "http_host": "127.0.0.1",
        "http_port": port,
        "stream_url": STREAM_URL,
        "unsafe_allow_unsigned_webhooks": True,
        **settings,
    }
    if kind == "twilio":
        return serve_twilio_voice_app(factory, TwilioVoiceServerConfig(**listeners))
    return serve_telnyx_voice_app(
        factory, TelnyxVoiceServerConfig(telnyx_api_key="KEY-test", **listeners)
    )


@asynccontextmanager
async def running_server(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    token: str | None = None,
    allow_query_token: bool = False,
    session_factory: Callable[[], Any] = FakeSession,
    stop_on_signal: bool = False,
    max_sessions: int = 4,
    **settings: Any,
) -> AsyncIterator[RunningServer]:
    """Serve ``kind`` until the block ends.

    The phone servers read their token from ``EASYCAT_SERVE_TOKEN`` and always
    wait for a signal, so both seams are patched for them. ``stop_on_signal``
    leaves every server waiting for the real one.
    """
    if token is None:
        monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    else:
        monkeypatch.setenv("EASYCAT_SERVE_TOKEN", token)
    stop_event = asyncio.Event()
    if not stop_on_signal:
        monkeypatch.setattr(phone_server, "create_shutdown_event", lambda: stop_event)
    gates: list[CapacityGate[Any]] = []
    original_init = CapacityGate.__init__

    def recording_init(self: CapacityGate[Any], max_sessions: int) -> None:
        original_init(self, max_sessions)
        gates.append(self)

    monkeypatch.setattr(CapacityGate, "__init__", recording_init)
    connections: list[Any] = []
    sessions: list[Any] = []

    def factory(connection: Any) -> Any:
        connections.append(connection)
        session = session_factory()
        sessions.append(session)
        return session

    port = _free_port()
    task = asyncio.create_task(
        _serve(
            kind,
            port,
            factory,
            None if stop_on_signal else stop_event,
            token=token,
            allow_query_token=allow_query_token,
            max_sessions=max_sessions,
            **settings,
        )
    )
    try:
        await _wait_until_listening(port, task)
        yield RunningServer(port, gates[-1], task, stop_event, connections, sessions)
    finally:
        if not task.done():
            if stop_on_signal:
                task.cancel()
            stop_event.set()
            await asyncio.wait({task}, timeout=5)


async def _wait_until_listening(port: int, task: asyncio.Task[None]) -> None:
    for _ in range(500):
        if task.done():
            await task
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.01)
            continue
        writer.close()
        await writer.wait_closed()
        return
    raise TimeoutError(f"nothing listens on port {port}")


async def wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    for _ in range(int(timeout / 0.005)):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise TimeoutError
