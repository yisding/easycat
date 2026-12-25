"""The caller closes a real WebSocket."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import websockets

from easycat import Session
from easycat.audio.format import PCM16_MONO_16K
from easycat.transports import WebSocketConnectionTransport, WebSocketTransportConfig

from .harness import (
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    UpperAgent,
    make_chunk,
    voice_session,
)

pytestmark = pytest.mark.integration_socket


@asynccontextmanager
async def _call(
    port: int, agent: Any, stt: ScriptedSTT
) -> AsyncIterator[tuple[Session, websockets.ClientConnection]]:
    """Call ``agent`` and say something. Yields the session and the caller's connection."""
    started: asyncio.Future[Session] = asyncio.get_running_loop().create_future()
    over = asyncio.Event()

    async def handler(ws: Any) -> None:
        session = voice_session(
            WebSocketConnectionTransport(
                ws, WebSocketTransportConfig(audio_format=PCM16_MONO_16K)
            ),
            agent,
            stt=stt,
            tts=RecordingTTS(chunk_sizes=(640,)),
            vad=ScriptedVAD(["start", "stop"]),
        )
        await session.start()
        started.set_result(session)
        await over.wait()

    async with (
        websockets.serve(handler, "127.0.0.1", port),
        websockets.connect(f"ws://127.0.0.1:{port}") as caller,
    ):
        session = await asyncio.wait_for(started, timeout=3.0)
        try:
            assert session.is_running
            assert json.loads(await caller.recv())["type"] == "ready"
            await caller.send(make_chunk().data)
            await caller.send(make_chunk().data)
            yield session, caller
        finally:
            await session.stop(force=True)
            over.set()


async def test_the_session_stops_running(unused_tcp_port: int) -> None:
    stt = ScriptedSTT(["hello"])
    async with _call(unused_tcp_port, UpperAgent(), stt) as (session, caller):
        await stt.wait_for_start_calls(1, timeout=3.0)
        pipeline = session._audio_input.task
        assert pipeline is not None

        await caller.close()

        await asyncio.wait_for(pipeline, timeout=3.0)
        assert not session.is_running


async def test_stop_does_not_wait_for_a_slow_agent(unused_tcp_port: int) -> None:
    agent_started = asyncio.Event()

    class SlowAgent:
        async def run(self, text: str) -> str:
            agent_started.set()
            await asyncio.sleep(2.0)
            return text.upper()

    async with _call(unused_tcp_port, SlowAgent(), ScriptedSTT(["hello"])) as (session, caller):
        await asyncio.wait_for(agent_started.wait(), timeout=3.0)

        await caller.close()

        await asyncio.wait_for(session.stop(), timeout=5.0)
