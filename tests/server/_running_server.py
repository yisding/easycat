"""Run each server kind on loopback ports, the way an application starts it."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest

from easycat._internal.signals import scoped_shutdown_signal_handlers
from easycat._launch.places import server_for
from easycat.app import VoiceApp
from easycat.server import (
    BrowserServerConfig,
    CapacityGate,
    TelnyxServerConfig,
    TwilioServerConfig,
    WebSocketServerConfig,
)
from easycat.server.config import ServerConfig

SERVER_KINDS = ("browser", "websocket", "twilio", "telnyx")
STREAM_URL = "wss://example.invalid/media"


class FakeSession:
    """A session whose graceful ``stop`` can be told to hang until it is forced, or to fail."""

    def __init__(self, *, hang_until_force: bool = False, needs_force: bool = False) -> None:
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.force_stopped = asyncio.Event()
        self._hang_until_force = hang_until_force
        self._needs_force = needs_force

    async def start(self) -> None:
        self.started.set()

    async def stop(self, *, force: bool = False) -> None:
        if force:
            self.force_stopped.set()
        elif self._needs_force:
            raise RuntimeError("a provider is still closing")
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


def _config(kind: str, port: int, **settings: Any) -> ServerConfig:
    settings = {"host": "127.0.0.1", "port": port, **settings}
    if kind == "browser":
        return BrowserServerConfig(**settings)
    if kind == "websocket":
        return WebSocketServerConfig(**settings)
    settings = {
        "media_port": _free_port(),
        "stream_url": STREAM_URL,
        "unsafe_allow_unsigned_webhooks": True,
        **settings,
    }
    if kind == "twilio":
        return TwilioServerConfig(**settings)
    pytest.importorskip("cryptography")
    return TelnyxServerConfig(telnyx_api_key="KEY-test", **settings)


@asynccontextmanager
async def running_server(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    token: str | None = None,
    session_factory: Callable[[], Any] = FakeSession,
    stop_on_signal: bool = False,
    max_sessions: int = 4,
    **settings: Any,
) -> AsyncIterator[RunningServer]:
    """Serve ``kind`` until the block ends.

    ``stop_on_signal`` also ends it when the process gets a signal, as ``VoiceApp.run`` does.
    """
    if token is None:
        monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    else:
        monkeypatch.setenv("EASYCAT_SERVE_TOKEN", token)
    stop_event = asyncio.Event()
    gates: list[CapacityGate[Any]] = []
    original_init = CapacityGate.__init__

    def recording_init(self: CapacityGate[Any], max_sessions: int) -> None:
        original_init(self, max_sessions)
        gates.append(self)

    monkeypatch.setattr(CapacityGate, "__init__", recording_init)
    connections: list[Any] = []
    sessions: list[Any] = []

    def per_session(_app: VoiceApp, connection: Any) -> Any:
        connections.append(connection)
        session = session_factory()
        sessions.append(session)
        return session

    port = _free_port()
    config = _config(kind, port, max_sessions=max_sessions, **settings)

    async def serve() -> None:
        signals = (
            scoped_shutdown_signal_handlers(
                asyncio.get_running_loop(), stop_event, first_signal_only=True
            )
            if stop_on_signal
            else contextlib.nullcontext()
        )
        with signals:
            await server_for(config).serve(
                VoiceApp(agent=None), config, per_session=per_session, stop=stop_event
            )

    task = asyncio.create_task(serve())
    try:
        await _wait_until_listening(port, task)
        yield RunningServer(port, gates[-1], task, stop_event, connections, sessions)
    finally:
        if not task.done():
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
