"""End-to-end tests for session lifecycle: stop, shutdown, hang prevention, WebRTC edge cases.

Consolidated from test_stop_hang.py and test_transport_e2e.py.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from collections.abc import Callable

import pytest
import websockets

from easycat.audio.format import PCM16_MONO_16K
from easycat.config import create_session
from easycat.transports import WebSocketConnectionTransport, WebSocketTransportConfig

from .harness import (
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    UpperAgent,
    make_chunk,
    make_test_config,
    patch_provider_factories,
)

pytestmark = pytest.mark.integration_socket

FAST_TURN_MS = 1

_HAS_AIOHTTP = importlib.util.find_spec("aiohttp") is not None
_HAS_AIORTC = importlib.util.find_spec("aiortc") is not None
_HAS_WEBRTC_DEPS = _HAS_AIORTC and _HAS_AIOHTTP

_unused_tcp_port_factory: Callable[[], int] | None = None


@pytest.fixture(autouse=True)
def _set_unused_tcp_port_factory(unused_tcp_port_factory: Callable[[], int]) -> None:
    global _unused_tcp_port_factory
    _unused_tcp_port_factory = unused_tcp_port_factory


def _unused_port() -> int:
    assert _unused_tcp_port_factory is not None
    return _unused_tcp_port_factory()


# ── Agent helpers ──────────────────────────────────────────────────


class SlowAgent:
    """Agent that takes a configurable time to respond."""

    def __init__(self, delay: float = 2.0, *, started: asyncio.Event | None = None) -> None:
        self._delay = delay
        self._started = started

    async def run(self, text: str) -> str:
        if self._started is not None:
            self._started.set()
        await asyncio.sleep(self._delay)
        return text.upper()


# ── Session stop after disconnect ──────────────────────────────────


@pytest.mark.asyncio
async def test_is_running_becomes_false_after_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After transport disconnect, is_running should become False automatically."""
    stt = ScriptedSTT(["hello"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    from easycat.session.turn_manager import TurnTakingConfig

    port = _unused_port()
    result_future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    async def handler(ws) -> None:
        transport = WebSocketConnectionTransport(
            ws, WebSocketTransportConfig(audio_format=PCM16_MONO_16K)
        )
        session = create_session(
            make_test_config(
                transport=transport,
                agent=UpperAgent(),
                turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
            )
        )
        await session.start()
        assert session.is_running

        # Wait for client disconnect
        await ws.wait_closed()
        pipeline_task = session._audio_router.pipeline_task
        assert pipeline_task is not None
        await asyncio.wait_for(pipeline_task, timeout=3.0)

        # is_running should be False now (pipeline exited)
        if not result_future.done():
            result_future.set_result(session.is_running)
        await session.stop()

    server = await websockets.serve(handler, "127.0.0.1", port)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.recv()  # ready
            await ws.send(make_chunk().data)
            await ws.send(make_chunk().data)
            await stt.wait_for_start_calls(1, timeout=3.0)

        is_running = await asyncio.wait_for(result_future, timeout=5.0)
        assert not is_running, "is_running should be False after transport disconnect"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_stop_completes_after_slow_agent_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop() should complete promptly even if a slow agent was interrupted."""
    stt = ScriptedSTT(["hello"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    from easycat.session.turn_manager import TurnTakingConfig

    port = _unused_port()
    stop_result: asyncio.Future[str] = asyncio.get_running_loop().create_future()
    handler_done = asyncio.Event()
    agent_started = asyncio.Event()

    async def handler(ws) -> None:
        transport = WebSocketConnectionTransport(
            ws, WebSocketTransportConfig(audio_format=PCM16_MONO_16K)
        )
        session = create_session(
            make_test_config(
                transport=transport,
                agent=SlowAgent(started=agent_started),
                turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
            )
        )
        await session.start()
        await ws.wait_closed()
        try:
            await asyncio.wait_for(session.stop(), timeout=5.0)
            stop_result.set_result("ok")
        except TimeoutError:
            stop_result.set_result("hung")
            await session.stop(force=True)
        handler_done.set()

    server = await websockets.serve(handler, "127.0.0.1", port)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            ready = json.loads(await ws.recv())
            assert ready["type"] == "ready"
            await ws.send(make_chunk().data)
            await ws.send(make_chunk().data)
            await asyncio.wait_for(agent_started.wait(), timeout=3.0)

        await asyncio.wait_for(handler_done.wait(), timeout=10.0)
        assert stop_result.result() == "ok"
    finally:
        server.close()
        await server.wait_closed()


# ── Session double-stop and shutdown ───────────────────────────────


# ── WebRTC edge cases ──────────────────────────────────────────────
