"""Tests for session integration with outbound calling features.

Verifies that create_session() wires outbound helpers correctly and that
the helpers respond to events within the session lifecycle.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from easycat.config import OutboundCallConfig, TelephonyConfig
from easycat.events import (
    CallAnswered,
    CallEnded,
    CallScreening,
    EventBus,
    STTFinal,
    STTPartial,
    VoicemailDetected,
)
from easycat.telephony.call_state import (
    CallStateChanged,
    OutboundCallState,
    OutboundCallStateMachine,
)
from easycat.telephony.ivr import IVRAction, IVRNavigator

# ── Helper factory tests ──────────────────────────────────────────


async def _wait_agent(_ctx: dict) -> dict:
    return {"action": "wait"}


_OUTBOUND_HELPERS = {
    "OutboundCallStateMachine",
    "CallScreeningDetector",
    "STTAMDFusionClassifier",
    "PostScreeningVoicemailDetector",
}
_EVERY_HELPER = {"DTMFAggregator", "VoicemailDetector", "IVRNavigator", *_OUTBOUND_HELPERS}
_OUTBOUND = OutboundCallConfig(from_number="+15551234567")


@pytest.mark.parametrize(
    ("config", "present"),
    [
        pytest.param(None, set(), id="no-telephony"),
        pytest.param(
            TelephonyConfig(enable_dtmf_aggregator=True, enable_voicemail_detector=False),
            {"DTMFAggregator"},
            id="keys",
        ),
        pytest.param(
            TelephonyConfig(enable_dtmf_aggregator=False, enable_voicemail_detector=True),
            {"VoicemailDetector"},
            id="voicemail",
        ),
        pytest.param(TelephonyConfig(outbound=_OUTBOUND), _OUTBOUND_HELPERS, id="outbound"),
        pytest.param(
            TelephonyConfig(outbound=replace(_OUTBOUND, ivr_agent_callback=_wait_agent)),
            {"IVRNavigator", *_OUTBOUND_HELPERS},
            id="outbound-with-ivr-agent",
        ),
    ],
)
def test_helpers_follow_the_config_and_start_and_stop_without_a_loop(
    config: TelephonyConfig | None, present: set[str]
) -> None:
    from easycat.telephony.wiring import create_telephony_helpers

    helpers = create_telephony_helpers(EventBus(), config).helpers
    names = [type(helper).__name__ for helper in helpers]
    assert len(names) == len(set(names))
    assert _EVERY_HELPER & set(names) == present
    # Not a coroutine on purpose: teardown may run after the loop is gone.
    for helper in helpers:
        helper.start()
    outbound = [helper for helper in helpers if hasattr(helper, "_started")]
    assert all(helper._started for helper in outbound)
    for helper in helpers:
        helper.stop()
    assert not any(helper._started for helper in outbound)


# ── Pipeline flow tests ──────────────────────────────────────────


class TestOutboundSessionPipeline:
    @pytest.mark.asyncio
    async def test_outbound_stt_events_reach_screening_detector(self) -> None:
        """STTPartial events reach CallScreeningDetector through shared bus."""
        from easycat.telephony.wiring import create_telephony_helpers

        bus = EventBus()
        config = TelephonyConfig(
            outbound=OutboundCallConfig(
                from_number="+1555",
                enable_screening_detection=True,
            ),
        )
        helpers = create_telephony_helpers(bus, config).helpers
        for h in helpers:
            h.start()

        screening_events: list[CallScreening] = []
        bus.subscribe(CallScreening, screening_events.append)

        try:
            # Simulate call answered.
            await bus.emit(CallAnswered(call_sid="CA1"))
            # STTPartial reaches the screening detector.
            await bus.emit(STTPartial(text="please record your name and reason for calling"))
            assert len(screening_events) == 1
        finally:
            for h in helpers:
                h.stop()

    @pytest.mark.asyncio
    async def test_outbound_stt_events_reach_ivr_navigator(self) -> None:
        """STTFinal events reach IVRNavigator when activated."""
        from easycat.telephony.wiring import create_telephony_helpers

        received_prompts: list[str] = []

        async def _mock_agent(ctx: dict) -> dict:
            received_prompts.append(ctx["prompt"])
            return {"action": "wait"}

        bus = EventBus()
        config = TelephonyConfig(
            outbound=OutboundCallConfig(
                from_number="+1555",
                ivr_agent_callback=_mock_agent,
            ),
        )
        helpers = create_telephony_helpers(bus, config).helpers
        for h in helpers:
            h.start()

        # Find the IVR navigator and activate it.
        nav = next(h for h in helpers if isinstance(h, IVRNavigator))
        nav.activate()

        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            assert nav._active is True
            assert received_prompts == ["Press 1 for sales"]
        finally:
            for h in helpers:
                h.stop()

    @pytest.mark.asyncio
    async def test_classification_gate_intercepts_tts(self) -> None:
        """Classification gate buffers TTS during CLASSIFYING state."""
        from easycat.audio.format import AudioChunk, AudioFormat
        from easycat.events import TTSAudio

        bus = EventBus()
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            classification_gate=True,
            classification_gate_timeout_s=5.0,
        )
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            assert sm.state == OutboundCallState.CLASSIFYING
            assert sm.gate.is_buffering

            # TTS audio should be buffered.
            chunk = AudioChunk(
                data=b"\x00" * 100,
                format=AudioFormat(sample_rate=16000, channels=1, sample_width=2),
            )
            await bus.emit(TTSAudio(chunk=chunk))
            assert len(sm.gate.buffer) == 1

            # Classify as human — gate releases.
            await bus.emit(VoicemailDetected(result="human"))
            assert sm.state == OutboundCallState.HUMAN
            assert not sm.gate.is_buffering
        finally:
            sm.stop()


# ── State reaction tests ──────────────────────────────────────────


# ── Full call flow tests ──────────────────────────────────────────


class _StubWebSocket:
    """Minimal stand-in for a media websocket (the transports only send/close)."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def close(self, *args: object) -> None:
        return None


class TestInboundCallIsNotAdoptedByOutboundMachine:
    """gh 1098: an inbound call must not be adopted by the outbound machine.

    The inbound media transports emit ``CallAnswered`` "for a consistent
    inbound + outbound lifecycle", and ``_matches_active_call`` accepted any
    SID while ``_call_sid`` was empty — which it always is on a fresh inbound
    session. The machine then closed its classification gate and started both
    timers for a call it never placed.
    """

    @pytest.mark.asyncio
    async def test_inbound_answered_does_not_close_the_classification_gate(self) -> None:
        """~30 s of withheld bot audio: nothing resolves an inbound classification.

        AMD and fusion events are outbound-only and
        ``_handle_classifying_stt_final`` defers to fusion, so the machine sat
        in CLASSIFYING for the whole ``detection_timeout_s`` and the caller
        heard silence until the UNKNOWN timeout flushed the buffer.
        """
        from easycat.audio.format import AudioChunk, AudioFormat
        from easycat.events import TTSAudio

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

    @pytest.mark.asyncio
    async def test_inbound_answered_starts_no_max_duration_timer(self) -> None:
        """No bogus terminal record for a live inbound call.

        ``_max_duration_coro`` fired at ``max_call_duration_s``: the owned-call
        hangup is a no-op for a call the manager does not own, but the machine
        still transitioned to ENDED and emitted
        ``CallEnded(disposition="max_duration")`` for a live inbound SID.
        """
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

    @pytest.mark.asyncio
    async def test_outbound_answered_still_classifies(self) -> None:
        """The outbound path is unaffected, with or without an explicit direction."""
        for direction in ("outbound", None):
            bus = EventBus()
            sm = OutboundCallStateMachine(bus, classification_timeout_s=60)
            sm.start()
            try:
                await bus.emit(CallAnswered(call_sid="CA-out", direction=direction))
                assert sm.state == OutboundCallState.CLASSIFYING, direction
            finally:
                sm.stop()

    @pytest.mark.asyncio
    async def test_inbound_ended_is_not_adopted_by_outbound_machine(self) -> None:
        """An inbound call's own hangup must not be journaled as an outbound call ending.

        gh 1153: the inbound media transports emit ``CallEnded`` on the same
        session bus "for a consistent inbound + outbound lifecycle" (mirroring
        ``CallAnswered``), and ``_matches_active_call`` accepts any SID while
        ``_call_sid`` is empty -- which it always is for a machine that never
        placed a call. Unguarded, the outbound machine would adopt the inbound
        hangup and transition to ENDED, corrupting anything downstream that
        consumes ``CallStateChanged`` (e.g. ``CallDispositionTracker``).
        ``CallEnded.direction`` (mirroring ``CallAnswered``'s gh-1098 field)
        and the matching guard in ``_on_ended`` close that gap.

        Note: an analogous ``CallFailed`` gap does not exist in practice --
        no inbound producer in this codebase ever emits ``CallFailed`` (it is
        only raised by the outbound call-placement path in
        ``telephony/outbound.py`` and ``telephony/telnyx_webhooks.py``'s webhook
        parser for a call that path itself placed), and ``_on_failed``'s
        current unguarded behavior is exactly what ``test_outbound_busy`` /
        ``test_outbound_no_answer`` (``tests/telephony/test_outbound_integration.py``)
        intentionally rely on: an outbound call can legitimately fail before
        ``CallInitiated`` ever sets ``call_sid``.
        """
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

    @pytest.mark.asyncio
    async def test_outbound_ended_still_terminates(self) -> None:
        """The outbound path is unaffected, with or without an explicit direction.

        Mirrors ``test_outbound_answered_still_classifies``: a legitimate
        outbound call may end (or fail, per ``test_outbound_busy`` /
        ``test_outbound_no_answer``) before ``CallInitiated`` ever set
        ``call_sid``, so ``_on_ended`` must still adopt an un-marked or
        explicitly outbound ``CallEnded``.
        """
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

    @pytest.mark.asyncio
    async def test_inbound_transports_mark_their_call_answered_and_ended_inbound(self) -> None:
        """Producer lock: both inbound media transports mark their lifecycle events.

        Drives the real Twilio and Telnyx media transports through a
        ``start`` + ``stop`` and asserts the events they publish on the shared
        session bus carry ``direction="inbound"`` -- the marker the guards in
        ``_on_answered`` (gh 1098) and ``_on_ended`` (gh 1153) key off. Without
        it the outbound machine has nothing to tell an unrelated inbound call
        apart from a call it placed itself.
        """
        from easycat.transports.telnyx import TelnyxTransport, TelnyxTransportConfig
        from easycat.transports.twilio import TwilioTransport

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
