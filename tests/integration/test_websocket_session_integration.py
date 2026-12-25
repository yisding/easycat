from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import pytest
import websockets

from easycat.agents.base import AgentBridgeEvent
from easycat.config import create_session
from easycat.events import AgentDelta, Interruption, STTFinal, TurnStarted
from easycat.transports import WebSocketConnectionTransport, WebSocketTransportConfig
from tests._bridge_helpers import _TestBridgeBase

from .harness import (
    EventCollector,
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    make_chunk,
    make_test_config,
    patch_provider_factories,
    recv_ws_binary,
    recv_ws_json,
)


class TwoSentenceStreamingAgent(_TestBridgeBase):
    async def invoke(self, turn_input, recorder, cancel_token=None):
        yield AgentBridgeEvent(kind="text_delta", text="First sentence. ")
        yield AgentBridgeEvent(kind="text_delta", text="Second sentence.")
        yield AgentBridgeEvent(kind="done", text="First sentence. Second sentence.")


@pytest.mark.asyncio
@pytest.mark.integration_socket
async def test_create_session_websocket_streaming_barge_in(
    monkeypatch: pytest.MonkeyPatch,
    unused_tcp_port_factory: Callable[[], int],
) -> None:
    stt = ScriptedSTT(["hello websocket"])
    tts = RecordingTTS(chunk_sizes=(640, 640), chunk_delay_s=0.05)
    vad = ScriptedVAD(["start", "stop", "start"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    port = unused_tcp_port_factory()
    server_result: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()

    async def handler(ws: object) -> None:
        transport = WebSocketConnectionTransport(
            ws,
            WebSocketTransportConfig(audio_format=make_chunk().format),
        )
        session = create_session(
            make_test_config(transport=transport, agent=TwoSentenceStreamingAgent())
        )
        collector = EventCollector(session.event_bus)
        collector.subscribe(TurnStarted, STTFinal, AgentDelta, Interruption)

        await session.start()
        try:
            await collector.wait_for(Interruption, timeout=3.0)
            await stt.wait_for_start_calls(2, timeout=3.0)
            if not server_result.done():
                server_result.set_result(
                    {
                        "turn_starts": len(
                            [e for e in collector.events if isinstance(e, TurnStarted)]
                        ),
                        "stt_start_calls": stt.start_calls,
                        "tts_payloads": [payload.text for payload in tts.payloads],
                    }
                )
        except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            if not server_result.done():
                server_result.set_exception(exc)
        finally:
            await session.stop()

    server = await websockets.serve(handler, "127.0.0.1", port)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
            assert ready["type"] == "ready"

            await ws.send(json.dumps({"type": "config", "sample_rate": 16000}))
            await ws.send(make_chunk().data)
            await ws.send(make_chunk().data)

            # Session event frames (turn_started, stt_final, …) interleave
            # with control frames on the same socket; dispatch by type.
            fmt_msg = await recv_ws_json(ws, "audio_format", timeout=3.0)
            assert fmt_msg == {"type": "audio_format", "sample_rate": 16000}

            first_audio = await recv_ws_binary(ws, timeout=3.0)
            assert isinstance(first_audio, bytes)
            assert len(first_audio) == 640

            await ws.send(make_chunk().data)
            result = await asyncio.wait_for(server_result, timeout=4.0)
    finally:
        server.close()
        await server.wait_closed()

    assert result["turn_starts"] >= 2
    assert result["stt_start_calls"] >= 2
    assert result["tts_payloads"]
    assert str(result["tts_payloads"][0]).startswith("First sentence.")
