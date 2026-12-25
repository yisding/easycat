"""The state machine of outbound calls leaves alone a call that somebody else placed.

Both directions share the event bus of one session, so the machine also hears
``CallAnswered`` and ``CallEnded`` of the caller.
"""

from __future__ import annotations

import asyncio
import json

from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import CallAnswered, CallEnded, EventBus, TTSAudio
from easycat.telephony.call_state import (
    CallStateChanged,
    OutboundCallState,
    OutboundCallStateMachine,
)
from easycat.transports.telnyx import TelnyxTransport, TelnyxTransportConfig
from easycat.transports.twilio import TwilioTransport


class _StubWebSocket:
    """Minimal stand-in for a media websocket (the transports only send/close)."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def close(self, *args: object) -> None:
        return None


async def test_inbound_answered_does_not_close_the_classification_gate() -> None:
    """Nothing classifies an inbound call, so the caller would hear silence until the timeout."""
    bus = EventBus()
    sm = OutboundCallStateMachine(
        bus,
        classification_timeout_s=60,
        classification_gate=True,
        classification_gate_timeout_s=5.0,
    )
    sm.start()
    try:
        await bus.emit(CallAnswered(call_sid="CA-inbound", direction="inbound"))

        assert sm.state == OutboundCallState.INITIATING
        assert not sm.gate.is_buffering

        chunk = AudioChunk(
            data=b"\x00" * 100,
            format=AudioFormat(sample_rate=16000, channels=1, sample_width=2),
        )
        await bus.emit(TTSAudio(chunk=chunk))

        assert len(sm.gate.buffer) == 0, "inbound bot audio must not be withheld"
    finally:
        sm.stop()


async def test_inbound_answered_starts_no_max_duration_timer() -> None:
    bus = EventBus()
    ended: list[CallEnded] = []
    bus.subscribe(CallEnded, ended.append)
    sm = OutboundCallStateMachine(bus, classification_timeout_s=60, max_call_duration_s=0.05)
    sm.start()
    try:
        await bus.emit(CallAnswered(call_sid="CA-inbound", direction="inbound"))
        await asyncio.sleep(0.2)

        assert sm.state == OutboundCallState.INITIATING
        assert ended == [], "a live inbound call must not be journaled as ended"
    finally:
        sm.stop()


async def test_outbound_answered_still_classifies() -> None:
    for direction in ("outbound", None):
        bus = EventBus()
        sm = OutboundCallStateMachine(bus, classification_timeout_s=60)
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA-out", direction=direction))
            assert sm.state == OutboundCallState.CLASSIFYING, direction
        finally:
            sm.stop()


async def test_inbound_ended_is_not_adopted_by_outbound_machine() -> None:
    bus = EventBus()
    state_changes: list[CallStateChanged] = []
    bus.subscribe(CallStateChanged, state_changes.append)
    sm = OutboundCallStateMachine(bus, classification_timeout_s=60)
    sm.start()
    try:
        await bus.emit(
            CallEnded(call_sid="CA-inbound-hangup", duration_s=42.0, direction="inbound")
        )

        assert sm.state == OutboundCallState.INITIATING
        assert sm.call_sid == ""
        assert state_changes == [], "a live inbound call must not be journaled as ended"
    finally:
        sm.stop()


async def test_outbound_ended_still_terminates() -> None:
    """A call can end before ``CallInitiated`` names it, so an unmarked end counts as its own."""
    for direction in ("outbound", None):
        bus = EventBus()
        sm = OutboundCallStateMachine(bus, classification_timeout_s=60)
        sm.start()
        try:
            await bus.emit(CallEnded(call_sid="CA-out", direction=direction))
            assert sm.state == OutboundCallState.ENDED, direction
            assert sm.call_sid == "CA-out", direction
        finally:
            sm.stop()


async def test_inbound_transports_mark_their_call_answered_and_ended_inbound() -> None:
    """The state machine has only this mark to tell a caller from a call that it placed."""
    bus = EventBus()
    answered: list[CallAnswered] = []
    ended: list[CallEnded] = []
    bus.subscribe(CallAnswered, answered.append)
    bus.subscribe(CallEnded, ended.append)

    twilio = TwilioTransport(event_bus=bus)
    await twilio._handle_message(
        json.dumps(
            {
                "event": "start",
                "streamSid": "MZ1",
                "start": {
                    "streamSid": "MZ1",
                    "callSid": "CA1",
                    "mediaFormat": {
                        "encoding": "audio/x-mulaw",
                        "sampleRate": 8000,
                        "channels": 1,
                    },
                },
            }
        )
    )
    await twilio._handle_message(json.dumps({"event": "stop", "streamSid": "MZ1"}))
    await twilio._drain_emit_tasks()

    telnyx = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    telnyx._ws = _StubWebSocket()  # type: ignore[assignment]
    await telnyx._handle_message(
        json.dumps(
            {
                "event": "start",
                "start": {
                    "stream_id": "ST1",
                    "call_control_id": "CC1",
                    "media_format": {
                        "encoding": "L16",
                        "sample_rate": 16000,
                        "channels": 1,
                    },
                },
            }
        )
    )
    await telnyx._handle_message(json.dumps({"event": "stop", "stop": {"stream_id": "ST1"}}))
    await telnyx._drain_emit_tasks()

    assert [(event.call_sid, event.direction) for event in answered] == [
        ("CA1", "inbound"),
        ("CC1", "inbound"),
    ]
    assert [(event.call_sid, event.direction) for event in ended] == [
        ("CA1", "inbound"),
        ("CC1", "inbound"),
    ]
