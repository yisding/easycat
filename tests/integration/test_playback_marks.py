"""Tests for playback mark tracking and QueuePlaybackTransport integration."""

from __future__ import annotations

import asyncio

import pytest

from easycat.events import AgentFinal, PlaybackMarkAck
from easycat.session.turn_manager import TurnTakingConfig

from .harness import (
    EventCollector,
    QueuePlaybackTransport,
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    make_chunk,
    voice_session,
)

pytestmark = pytest.mark.integration_local

FAST_TURN = TurnTakingConfig(end_of_turn_silence_ms=1)


# ── Test agents ──────────────────────────────────────────────────────


class UpperAgent:
    async def run(self, text: str) -> str:
        return text.upper()


# ── Tests ────────────────────────────────────────────────────────────


async def test_playback_transport_full_turn() -> None:
    """QueuePlaybackTransport should work as a drop-in transport for a full turn.

    Since it extends QueueTransport and adds send_playback_mark, the session
    should detect playback-mark support and complete a turn normally.
    """
    transport = QueuePlaybackTransport()
    stt = ScriptedSTT(["hello"])
    tts = RecordingTTS(chunk_sizes=(640, 640))
    vad = ScriptedVAD(["start", "stop"])

    session = voice_session(transport, UpperAgent(), stt=stt, tts=tts, vad=vad)

    collector = EventCollector(session.event_bus)
    collector.subscribe(AgentFinal)

    await session.start()
    try:
        await transport.push_audio(make_chunk(), make_chunk())

        agent_final = await collector.wait_for(AgentFinal, timeout=3.0)
        assert agent_final.text == "HELLO"

        # The session should have detected the transport's send_playback_mark capability.
        assert session._audio_output._playback_ack_transport is transport
    finally:
        await transport.finish_input()
        await session.stop()


async def test_queue_playback_transport_records_marks() -> None:
    """QueuePlaybackTransport.send_playback_mark should record marks sequentially."""
    transport = QueuePlaybackTransport()

    # First call — auto-generated name.
    mark1 = await transport.send_playback_mark()
    assert mark1 == "mark_1"
    assert transport.playback_marks == ["mark_1"]

    # Second call — auto-generated name.
    mark2 = await transport.send_playback_mark()
    assert mark2 == "mark_2"
    assert transport.playback_marks == ["mark_1", "mark_2"]

    # Third call — explicit name.
    mark3 = await transport.send_playback_mark(name="custom_mark")
    assert mark3 == "custom_mark"
    assert transport.playback_marks == ["mark_1", "mark_2", "custom_mark"]


async def test_playback_mark_ack_event_received() -> None:
    """PlaybackMarkAck emitted on the event bus should be processed by the session handler."""
    transport = QueuePlaybackTransport()
    stt = ScriptedSTT(["hello"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop"])

    session = voice_session(transport, UpperAgent(), stt=stt, tts=tts, vad=vad)

    ack_events: list[PlaybackMarkAck] = []
    session.event_bus.subscribe(PlaybackMarkAck, lambda e: ack_events.append(e))

    await session.start()
    try:
        # Push audio to trigger a turn (VAD will fire "start").
        await transport.push_audio(make_chunk())
        # Give the pipeline a moment to process the audio and create the turn.
        for _ in range(20):
            if session._turn is not None:
                break
            await asyncio.sleep(0.05)
        assert session._turn is not None, "Expected an active turn"

        # Simulate a mark being tracked in the turn context's internal state.
        turn = session._turn
        assert turn is not None
        turn.playback_mark_to_bytes["test_mark"] = 1000

        # Emit a PlaybackMarkAck as if the transport reported playback progress.
        await session.event_bus.emit(PlaybackMarkAck(mark_name="test_mark"))

        # The handler should have consumed the mark from the tracking dict.
        assert "test_mark" not in turn.playback_mark_to_bytes

        # The ack log should have an entry.
        assert len(turn.playback_ack_log) == 1
        _, acked_bytes = turn.playback_ack_log[0]
        assert acked_bytes == 1000
    finally:
        await transport.finish_input()
        await session.stop()
