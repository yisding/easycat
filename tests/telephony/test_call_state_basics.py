"""An outbound call from the first ring to its end, and who the bot thinks answered it."""

from __future__ import annotations

import asyncio

import pytest

from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import (
    CallAnswered,
    CallEnded,
    CallFailed,
    CallInitiated,
    CallRinging,
    CallScreening,
    Event,
    EventBus,
    ScreeningTimedOut,
    STTFinal,
    TTSAudio,
    VoicemailDetected,
)
from easycat.telephony.call_state import (
    CallStateChanged,
    OutboundCallState,
    OutboundCallStateMachine,
)
from easycat.telephony.voicemail import STTAMDFusionClassifier

INITIATED = CallInitiated(call_sid="CA1", to="+15551234567", from_="+15557654321")
RINGING = CallRinging(call_sid="CA1")
ANSWERED = CallAnswered(call_sid="CA1")
SCREENED = CallScreening(call_sid="CA1", platform="ios")
ENDED = CallEnded(call_sid="CA1")
State = OutboundCallState


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([(INITIATED, State.INITIATING), (RINGING, State.RINGING)], id="rings"),
        pytest.param([(RINGING, State.RINGING), (ANSWERED, State.CLASSIFYING)], id="answered"),
        pytest.param([(ANSWERED, State.CLASSIFYING)], id="answered without ringing"),
        pytest.param(
            [(INITIATED, State.INITIATING), (ANSWERED, State.CLASSIFYING)]
            + [(INITIATED, State.CLASSIFYING)],
            id="reported twice",
        ),
        pytest.param(
            [
                (RINGING, State.RINGING),
                (CallFailed(call_sid="CA1", reason="busy"), State.ENDED),
            ],
            id="busy",
        ),
        pytest.param(
            [(CallFailed(call_sid="CA1", reason="blocked_unwanted", sip_code=607), State.ENDED)],
            id="blocked",
        ),
        pytest.param(
            [(ANSWERED, State.CLASSIFYING), (VoicemailDetected(result="human"), State.HUMAN)],
            id="the provider hears a person",
        ),
        pytest.param(
            [
                (ANSWERED, State.CLASSIFYING),
                (VoicemailDetected(result="machine"), State.VOICEMAIL),
            ],
            id="the provider hears a machine",
        ),
        pytest.param(
            [(ANSWERED, State.CLASSIFYING), (STTFinal(text="Hello?"), State.HUMAN)],
            id="somebody says hello",
        ),
        pytest.param(
            [
                (ANSWERED, State.CLASSIFYING),
                (
                    STTFinal(
                        text="Please leave a message after the tone and we will get back to you"
                    ),
                    State.CLASSIFYING,
                ),
            ],
            id="a long greeting decides nothing",
        ),
        pytest.param(
            [
                (ANSWERED, State.CLASSIFYING),
                (SCREENED, State.SCREENING),
                (STTFinal(text="Hello, how can I help you?"), State.HUMAN),
            ],
            id="screened, then accepted",
        ),
        pytest.param(
            [
                (ANSWERED, State.CLASSIFYING),
                (SCREENED, State.SCREENING),
                (VoicemailDetected(result="machine"), State.VOICEMAIL),
            ],
            id="screened, then voicemail",
        ),
        pytest.param(
            [(ANSWERED, State.CLASSIFYING), (SCREENED, State.SCREENING), (ENDED, State.ENDED)],
            id="screened, then declined",
        ),
        pytest.param([(ENDED, State.ENDED)], id="ends at once"),
        pytest.param([(RINGING, State.RINGING), (ENDED, State.ENDED)], id="ends while it rings"),
        pytest.param(
            [
                (ANSWERED, State.CLASSIFYING),
                (VoicemailDetected(result="human"), State.HUMAN),
                (ENDED, State.ENDED),
            ],
            id="ends after a talk",
        ),
        pytest.param(
            [
                (INITIATED, State.INITIATING),
                (ANSWERED, State.CLASSIFYING),
                (CallFailed(call_sid="CA2", reason="busy"), State.CLASSIFYING),
                (VoicemailDetected(result="machine", call_sid="CA2"), State.CLASSIFYING),
                (CallScreening(call_sid="CA2", platform="ios"), State.CLASSIFYING),
                (SCREENED, State.SCREENING),
                (ScreeningTimedOut(call_sid="CA2"), State.SCREENING),
                (ScreeningTimedOut(call_sid="CA1"), State.HUMAN),
            ],
            id="another call changes nothing",
        ),
        pytest.param(
            [
                (INITIATED, State.INITIATING),
                (ANSWERED, State.CLASSIFYING),
                (VoicemailDetected(result="machine", call_sid="CA1"), State.VOICEMAIL),
            ],
            id="a verdict that names the call",
        ),
    ],
)
async def test_the_state_after_each_event(steps: list[tuple[Event, OutboundCallState]]) -> None:
    bus = EventBus()
    machine = OutboundCallStateMachine(bus, classification_timeout_s=60)
    machine.start()
    try:
        assert machine.state == State.INITIATING
        for event, state in steps:
            await bus.emit(event)
            assert machine.state == state, event
    finally:
        machine.stop()


class TestOutboundCallStateMachine:
    async def test_stale_amd_does_not_fuse_into_active_call(self) -> None:
        bus = EventBus()
        classifier = STTAMDFusionClassifier(bus, stt_timeout_s=0.01)
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            expect_fused_voicemail=True,
        )
        classifier.start()
        sm.start()
        try:
            await bus.emit(CallInitiated(call_sid="CA1", to="+15551234567", from_="+15557654321"))
            await bus.emit(CallAnswered(call_sid="CA1"))

            await bus.emit(VoicemailDetected(result="machine", call_sid="CA2"))
            await asyncio.sleep(0.05)
            assert sm.state == OutboundCallState.CLASSIFYING

            await bus.emit(VoicemailDetected(result="machine", call_sid="CA1"))
            await asyncio.sleep(0.05)
            assert sm.state == OutboundCallState.VOICEMAIL
        finally:
            classifier.stop()
            sm.stop()

    async def test_fused_classifying_does_not_promote_short_stt_to_human(self) -> None:
        """Fusion-enabled classification waits for AMD/fusion instead of short STT."""
        bus = EventBus()
        flushed: list[list[TTSAudio]] = []
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            classification_gate=True,
            expect_fused_voicemail=True,
        )
        sm.set_gate_flush_callback(flushed.append)
        sm.start()
        fmt = AudioFormat(sample_rate=16000, channels=1, sample_width=2)
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            assert sm.state == OutboundCallState.CLASSIFYING
            assert sm.gate.is_buffering
            await bus.emit(TTSAudio(chunk=AudioChunk(data=b"\x00" * 100, format=fmt)))
            assert len(sm.gate.buffer) == 1

            await bus.emit(STTFinal(text="leave your message"))

            assert sm.state == OutboundCallState.CLASSIFYING
            assert sm.gate.is_buffering
            assert len(sm.gate.buffer) == 1
            assert flushed == []
        finally:
            sm.stop()

    async def test_classify_timeout_to_unknown(self) -> None:
        bus = EventBus()
        sm = OutboundCallStateMachine(bus, classification_timeout_s=0.05)
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            assert sm.state == OutboundCallState.CLASSIFYING
            await asyncio.sleep(0.3)
            assert sm.state == OutboundCallState.UNKNOWN
        finally:
            sm.stop()

    async def test_state_change_emits_event(self) -> None:
        bus = EventBus()
        changes: list[CallStateChanged] = []
        bus.subscribe(CallStateChanged, changes.append)
        sm = OutboundCallStateMachine(bus, call_sid="CA1", classification_timeout_s=60)
        sm.start()
        try:
            await bus.emit(CallRinging(call_sid="CA1"))
            assert len(changes) == 1
            assert changes[0].old == OutboundCallState.INITIATING
            assert changes[0].new == OutboundCallState.RINGING
            assert changes[0].call_sid == "CA1"
        finally:
            sm.stop()

    async def test_state_observer_failure_preserves_committed_answer_invariants(self) -> None:
        bus = EventBus(handler_error_policy="raise")
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            max_call_duration_s=60,
            classification_gate=True,
        )
        sm.start()

        async def fail_state_observer(_event: CallStateChanged) -> None:
            raise RuntimeError("observer failed")

        subscription = bus.subscribe(CallStateChanged, fail_state_observer)
        try:
            with pytest.raises(RuntimeError, match="observer failed"):
                await bus.emit(CallAnswered(call_sid="CA1"))

            assert sm.state == OutboundCallState.CLASSIFYING
            assert sm.gate.is_buffering is True
            assert sm._timers.active("call_classification_timeout")
            assert sm._timers.active("call_max_duration")

            with pytest.raises(RuntimeError, match="observer failed"):
                await sm.transition(OutboundCallState.VOICEMAIL)

            assert sm.state == OutboundCallState.VOICEMAIL
            assert sm.gate.is_buffering is False
        finally:
            subscription.unsubscribe()
            sm.stop()

    async def test_reentrant_state_observer_does_not_apply_stale_gate_transition(self) -> None:
        bus = EventBus(handler_error_policy="raise")
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            classification_gate=True,
        )
        flushed: list[list[TTSAudio]] = []

        async def flush(events: list[TTSAudio]) -> None:
            flushed.append(events)

        async def redirect_human_to_voicemail(event: CallStateChanged) -> None:
            if event.new == OutboundCallState.HUMAN:
                await sm.transition(OutboundCallState.VOICEMAIL)

        sm.set_gate_flush_callback(flush)
        sm.start()
        subscription = bus.subscribe(CallStateChanged, redirect_human_to_voicemail)
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            opener = TTSAudio(
                chunk=AudioChunk(
                    data=b"opener",
                    format=AudioFormat(sample_rate=16_000, channels=1, sample_width=2),
                )
            )
            await bus.emit(opener)

            await sm.transition(OutboundCallState.HUMAN)

            assert sm.state == OutboundCallState.VOICEMAIL
            assert not sm.gate.is_buffering
            assert all(opener not in batch for batch in flushed)
        finally:
            subscription.unsubscribe()
            sm.stop()

    async def test_child_task_state_observer_must_transition_directly(self) -> None:
        bus = EventBus(handler_error_policy="raise")
        sm = OutboundCallStateMachine(bus)

        async def redirect_in_child(event: CallStateChanged) -> None:
            if event.new == OutboundCallState.HUMAN:
                await asyncio.gather(sm.transition(OutboundCallState.VOICEMAIL))

        subscription = bus.subscribe(CallStateChanged, redirect_in_child)
        try:
            with pytest.raises(RuntimeError, match="must await transition.*directly"):
                await asyncio.wait_for(sm.transition(OutboundCallState.HUMAN), timeout=1)
            assert sm.state == OutboundCallState.HUMAN
        finally:
            subscription.unsubscribe()

    async def test_fire_and_forget_observer_transition_cannot_race_settlement(self) -> None:
        bus = EventBus(handler_error_policy="raise")
        sm = OutboundCallStateMachine(bus)
        children: list[asyncio.Task[None]] = []

        async def spawn_redirect(event: CallStateChanged) -> None:
            if event.new == OutboundCallState.HUMAN:
                children.append(asyncio.create_task(sm.transition(OutboundCallState.VOICEMAIL)))
                await asyncio.sleep(0)

        subscription = bus.subscribe(CallStateChanged, spawn_redirect)
        try:
            await sm.transition(OutboundCallState.HUMAN)

            assert sm.state == OutboundCallState.HUMAN
            assert len(children) == 1
            with pytest.raises(RuntimeError, match="must await transition.*directly"):
                await children[0]
        finally:
            subscription.unsubscribe()

    async def test_observer_spawned_task_may_transition_after_settlement(self) -> None:
        """A stale inherited transition context must not reject later transitions."""
        bus = EventBus(handler_error_policy="raise")
        sm = OutboundCallStateMachine(bus)
        release = asyncio.Event()
        children: list[asyncio.Task[None]] = []

        async def follow_up() -> None:
            await release.wait()
            await sm.transition(OutboundCallState.VOICEMAIL)

        async def spawn_follow_up(event: CallStateChanged) -> None:
            if event.new == OutboundCallState.HUMAN:
                # The child copies the active transition context but first
                # runs only after the owning transition has settled.
                children.append(asyncio.create_task(follow_up()))

        subscription = bus.subscribe(CallStateChanged, spawn_follow_up)
        try:
            await sm.transition(OutboundCallState.HUMAN)
            assert sm.state == OutboundCallState.HUMAN
            assert len(children) == 1

            release.set()
            await asyncio.wait_for(children[0], timeout=1)
            assert sm.state == OutboundCallState.VOICEMAIL
        finally:
            release.set()
            subscription.unsubscribe()

    async def test_unrelated_concurrent_transition_waits_for_active_observer(self) -> None:
        bus = EventBus(handler_error_policy="raise")
        sm = OutboundCallStateMachine(bus)
        observer_started = asyncio.Event()
        release_observer = asyncio.Event()

        async def block_human_observer(event: CallStateChanged) -> None:
            if event.new == OutboundCallState.HUMAN:
                observer_started.set()
                await release_observer.wait()

        subscription = bus.subscribe(CallStateChanged, block_human_observer)
        human_task = asyncio.create_task(sm.transition(OutboundCallState.HUMAN))
        try:
            await asyncio.wait_for(observer_started.wait(), timeout=1)
            voicemail_task = asyncio.create_task(sm.transition(OutboundCallState.VOICEMAIL))
            await asyncio.sleep(0)

            assert not voicemail_task.done()
            assert sm.state == OutboundCallState.HUMAN

            release_observer.set()
            await asyncio.wait_for(asyncio.gather(human_task, voicemail_task), timeout=1)
            assert sm.state == OutboundCallState.VOICEMAIL
        finally:
            release_observer.set()
            await asyncio.gather(human_task, return_exceptions=True)
            subscription.unsubscribe()

    def test_idempotent_start_stop(self) -> None:
        bus = EventBus()
        sm = OutboundCallStateMachine(bus)
        sm.start()
        sm.start()
        assert sm._started is True
        sm.stop()
        sm.stop()
        assert sm._started is False

    async def test_max_duration_callback_failure_still_ends_and_emits(self) -> None:
        bus = EventBus()
        ended: list[CallEnded] = []
        ended_event = asyncio.Event()

        async def capture(event: CallEnded) -> None:
            ended.append(event)
            ended_event.set()

        async def failing_hangup(_call_sid: str) -> None:
            raise RuntimeError("Twilio unavailable")

        bus.subscribe(CallEnded, capture)
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            max_call_duration_s=0.01,
        )
        sm.set_max_duration_hangup(failing_hangup)
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            await asyncio.wait_for(ended_event.wait(), timeout=0.2)

            assert sm.state == OutboundCallState.ENDED
            assert len(ended) == 1
            assert ended[0].call_sid == "CA1"
            assert ended[0].disposition == "max_duration"
        finally:
            sm.stop()

    async def test_max_duration_hangup_precedes_terminal_transition_handlers(self) -> None:
        bus = EventBus()
        hangup_started = asyncio.Event()
        terminal_handler_started = asyncio.Event()
        release_terminal_handler = asyncio.Event()

        async def hangup(_call_sid: str) -> None:
            hangup_started.set()

        async def slow_terminal_handler(event: CallStateChanged) -> None:
            if event.new == OutboundCallState.ENDED:
                terminal_handler_started.set()
                await release_terminal_handler.wait()

        bus.subscribe(CallStateChanged, slow_terminal_handler)
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            max_call_duration_s=0.01,
        )
        sm.set_max_duration_hangup(hangup)
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            await asyncio.wait_for(terminal_handler_started.wait(), timeout=0.2)
            assert hangup_started.is_set()
        finally:
            release_terminal_handler.set()
            sm.stop()

    async def test_max_call_duration_timer_cancelled_on_call_end(self) -> None:
        bus = EventBus()
        sm = OutboundCallStateMachine(bus, classification_timeout_s=60, max_call_duration_s=60)
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            await bus.emit(CallEnded(call_sid="CA1"))
            assert not sm._timers.active("call_max_duration")
        finally:
            sm.stop()

    async def test_stop_cancels_every_owned_timer(self) -> None:
        bus = EventBus()
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            max_call_duration_s=60,
            late_voicemail_window_s=60,
        )
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            await bus.emit(VoicemailDetected(result="human"))

            assert not sm._timers.empty

            sm.stop()

            assert sm._timers.empty
        finally:
            sm.stop()


class TestCallStateMachineTimeBounds:
    async def test_timeout_cancels_on_classification(self) -> None:
        bus = EventBus()
        sm = OutboundCallStateMachine(bus, classification_timeout_s=0.1)
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            await bus.emit(VoicemailDetected(result="human"))
            assert sm.state == OutboundCallState.HUMAN
            await asyncio.sleep(0.15)
            # Should still be HUMAN, not UNKNOWN.
            assert sm.state == OutboundCallState.HUMAN
        finally:
            sm.stop()
