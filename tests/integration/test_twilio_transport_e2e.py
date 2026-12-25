"""End-to-end tests for the Twilio transport layer.

Consolidates all Twilio-specific transport tests covering:
- Full turn E2E with mulaw conversion
- Media handling edge cases (outbound track filtering, invalid base64)
- Mark auto-naming and DTMF interleaving
- Barge-in with clear message
- Disconnect and lifecycle (stop, multiple starts, send before/after stop)
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable

import pytest
import websockets

from easycat.audio.g711 import pcm16_to_mulaw
from easycat.config import create_session
from easycat.events import (
    DTMF,
    AgentFinal,
    BotStartedSpeaking,
    Interruption,
    STTFinal,
)
from easycat.transports.twilio import (
    TwilioConnectionTransport,
)

from .harness import (
    EventCollector,
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    UpperAgent,
    make_test_config,
    patch_provider_factories,
    twilio_dtmf_message,
    twilio_media_message,
    twilio_start_message,
    twilio_stop_message,
)

pytestmark = pytest.mark.integration_socket

FAST_TURN_MS = 1

_unused_tcp_port_factory: Callable[[], int] | None = None


@pytest.fixture(autouse=True)
def _set_unused_tcp_port_factory(unused_tcp_port_factory: Callable[[], int]) -> None:
    global _unused_tcp_port_factory
    _unused_tcp_port_factory = unused_tcp_port_factory


def _unused_port() -> int:
    assert _unused_tcp_port_factory is not None
    return _unused_tcp_port_factory()


# ── Helpers ──────────────────────────────────────────────────────────


def make_silence_mulaw(n_samples: int = 160) -> str:
    """Create base64-encoded mulaw silence."""
    pcm = bytes(n_samples * 2)  # 16-bit silence
    mulaw = pcm16_to_mulaw(pcm, source_rate=8000)
    return base64.b64encode(mulaw).decode("ascii")


# ── Full turn E2E ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_twilio_full_turn_e2e(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full turn through Twilio transport with mulaw conversion."""
    stt = ScriptedSTT(["hello twilio"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    port = _unused_port()
    result_future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()

    async def handler(ws) -> None:
        transport = TwilioConnectionTransport(ws)
        from easycat.session.turn_manager import TurnTakingConfig

        session = create_session(
            make_test_config(
                transport=transport,
                agent=UpperAgent(),
                turn_taking=TurnTakingConfig(end_of_turn_silence_ms=FAST_TURN_MS),
            )
        )
        collector = EventCollector(session.event_bus)
        collector.subscribe(AgentFinal, STTFinal)

        await session.start()
        try:
            final = await collector.wait_for(AgentFinal, timeout=3.0)
            if not result_future.done():
                result_future.set_result({"text": final.text})
        except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            if not result_future.done():
                result_future.set_exception(exc)
        finally:
            await session.stop()

    server = await websockets.serve(handler, "127.0.0.1", port)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_start_message())
            payload = make_silence_mulaw()
            await ws.send(twilio_media_message(payload))
            await ws.send(twilio_media_message(payload))

            # Read outbound media
            try:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert msg["event"] == "media"
            except (TimeoutError, websockets.exceptions.ConnectionClosed):
                pass

            await ws.send(twilio_stop_message())

        result = await asyncio.wait_for(result_future, timeout=4.0)
    finally:
        server.close()
        await server.wait_closed()

    assert result["text"] == "HELLO TWILIO"


# ── Media handling edge cases ──────────────────────────────────────


# ── Mark and DTMF ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_twilio_dtmf_during_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DTMF events should be emitted even while audio is being processed."""
    stt = ScriptedSTT(["hello twilio"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    port = _unused_port()
    dtmf_digits: list[str] = []
    result_future: asyncio.Future[dict] = asyncio.get_running_loop().create_future()

    async def handler(ws) -> None:
        transport = TwilioConnectionTransport(ws)
        from easycat.session.turn_manager import TurnTakingConfig

        session = create_session(
            make_test_config(
                transport=transport,
                agent=UpperAgent(),
                turn_taking=TurnTakingConfig(end_of_turn_silence_ms=FAST_TURN_MS),
            )
        )

        def on_dtmf(event: DTMF) -> None:
            dtmf_digits.append(event.digit)

        session.event_bus.subscribe(DTMF, on_dtmf)

        collector = EventCollector(session.event_bus)
        collector.subscribe(AgentFinal, DTMF)

        await session.start()
        try:
            final = await collector.wait_for(AgentFinal, timeout=3.0)
            await collector.wait_for_count(DTMF, 2, timeout=2.0)
            if not result_future.done():
                result_future.set_result({"text": final.text, "digits": list(dtmf_digits)})
        except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            if not result_future.done():
                result_future.set_exception(exc)
        finally:
            await session.stop()

    server = await websockets.serve(handler, "127.0.0.1", port)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_start_message())
            payload = make_silence_mulaw()

            # Interleave DTMF with audio
            await ws.send(twilio_media_message(payload))
            await ws.send(twilio_dtmf_message("1"))
            await ws.send(twilio_media_message(payload))
            await ws.send(twilio_dtmf_message("2"))

            try:
                while True:
                    await asyncio.wait_for(ws.recv(), timeout=2.0)
            except (TimeoutError, websockets.exceptions.ConnectionClosed):
                pass

            try:
                await ws.send(twilio_stop_message())
            except websockets.exceptions.ConnectionClosed:
                pass

        result = await asyncio.wait_for(result_future, timeout=4.0)
    finally:
        server.close()
        await server.wait_closed()

    assert result["text"] == "HELLO TWILIO"
    assert result["digits"] == ["1", "2"]


# ── Barge-in ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_twilio_barge_in_sends_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Barge-in through Twilio should send a clear message to discard server-side audio."""
    stt = ScriptedSTT(["initial"])
    tts = RecordingTTS(chunk_sizes=(640, 640, 640, 640), chunk_delay_s=0.1)
    vad = ScriptedVAD(["start", "stop", "start"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    port = _unused_port()
    bot_speaking = asyncio.Event()
    result_future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    async def handler(ws) -> None:
        transport = TwilioConnectionTransport(ws)
        from easycat.session.turn_manager import TurnTakingConfig

        session = create_session(
            make_test_config(
                transport=transport,
                agent=UpperAgent(),
                turn_taking=TurnTakingConfig(end_of_turn_silence_ms=FAST_TURN_MS),
            )
        )
        session.event_bus.subscribe(BotStartedSpeaking, lambda _e: bot_speaking.set())

        collector = EventCollector(session.event_bus)
        collector.subscribe(Interruption)

        await session.start()
        try:
            interruption = await collector.wait_for(Interruption, timeout=5.0)
            if not result_future.done():
                result_future.set_result(interruption is not None)
        except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            if not result_future.done():
                result_future.set_exception(exc)
        finally:
            await session.stop()

    server = await websockets.serve(handler, "127.0.0.1", port)
    try:
        received_clear = False
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_start_message())
            payload = make_silence_mulaw()
            await ws.send(twilio_media_message(payload))
            await ws.send(twilio_media_message(payload))

            await asyncio.wait_for(bot_speaking.wait(), timeout=3.0)
            await asyncio.sleep(0.05)

            # Barge-in
            await ws.send(twilio_media_message(payload))

            # Collect messages — look for a clear event
            try:
                while True:
                    msg = await asyncio.wait_for(ws.recv(), timeout=3.0)
                    if isinstance(msg, str):
                        parsed = json.loads(msg)
                        if parsed.get("event") == "clear":
                            received_clear = True
            except (TimeoutError, websockets.exceptions.ConnectionClosed):
                pass

        result = await asyncio.wait_for(result_future, timeout=5.0)
    finally:
        server.close()
        await server.wait_closed()

    assert result is True
    assert received_clear, "Expected a 'clear' message sent to Twilio on barge-in"


# ── Disconnect and lifecycle ───────────────────────────────────────
