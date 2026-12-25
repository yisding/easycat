"""Who or what answered a call: the provider's verdict, the greeting, and both together."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from easycat.events import CallAnswered, CallInitiated, EventBus, STTFinal, VoicemailDetected
from easycat.telephony.telnyx_webhooks import parse_telnyx_call_event
from easycat.telephony.voicemail import (
    PostScreeningVoicemailDetector,
    STTAMDFusionClassifier,
    classify_greeting,
    parse_twilio_amd_webhook,
)

# ── The phone provider's verdict ──────────────────────────────────


@pytest.mark.parametrize(
    ("answered_by", "who"),
    [
        ("human", "human"),
        ("HUMAN", "human"),
        ("machine_start", "machine"),
        ("machine_end_beep", "machine"),
        ("machine_end_silence", "machine"),
        ("machine_end_other", "machine"),
        ("fax", "machine"),
        ("unknown", "unknown"),
        ("something_new", "unknown"),
    ],
)
def test_twilio_says_who_answered(answered_by: str, who: str) -> None:
    event = parse_twilio_amd_webhook(
        {
            "AccountSid": "AC123",
            "ApiVersion": "2010-04-01",
            "CallSid": "CA456",
            "CallStatus": "in-progress",
            "Called": "+15551234567",
            "Caller": "+15559876543",
            "AnsweredBy": answered_by,
            "MachineDetectionDuration": "3500",
        }
    )
    assert event is not None
    assert (event.result, event.call_sid) == (who, "CA456")


@pytest.mark.parametrize("params", [{"CallSid": "CA123"}, {"AnsweredBy": ""}, {"AnsweredBy": 42}])
def test_a_twilio_report_without_a_verdict_is_no_event(params: dict[str, Any]) -> None:
    assert parse_twilio_amd_webhook(params) is None


@pytest.mark.parametrize(
    ("verdict", "who"),
    [
        ("human", "human"),
        ("human_residence", "human"),
        ("human_business", "human"),
        ("machine", "machine"),
        ("machine_greeting", "machine"),
        ("machine_beep", "machine"),
        ("machine_silence", "machine"),
        ("fax", "machine"),
        ("fax_detected", "machine"),
        ("beep", "machine"),
        ("unknown", "unknown"),
        ("something_new", "unknown"),
    ],
)
def test_telnyx_says_who_answered(verdict: str, who: str) -> None:
    payload = {"call_control_id": "v3:1", "result": verdict}
    event = parse_telnyx_call_event(
        {"event_type": "call.machine.detection.ended", "payload": payload}
    )
    assert isinstance(event, VoicemailDetected)
    assert (event.result, event.call_sid) == (who, "v3:1")


# ── The words of the greeting ─────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "who"),
    [
        ("Hi you've reached John, please leave a message after the beep", "machine"),
        ("I'm not available right now", "machine"),
        ("The voicemail box of 555-1234 is full", "machine"),
        ("The voicemail box is full and cannot accept messages", "machine"),
        ("The person you are trying to reach is not available", "machine"),
        ("The Google subscriber you are trying to reach", "machine"),
        ("Hey! If this is important, leave a message. Otherwise text me.", "machine"),
        ("Sorry, I can't come to the phone right now.", "machine"),
        ("If you know your party's extension, you may dial it at any time", "machine"),
        ("Hello?", "human"),
        ("Hello? ... Hello?", "human"),
        ("Hi this is John, what's up?", "human"),
        # A person can say what a machine says, and then asks something.
        ("She's not available right now. Can I take a message?", "human"),
        ("You've reached Smith Dental, how can I help you?", "human"),
        ("He can't come to the phone. Would you like to leave a message?", "human"),
        ("Would you like to leave a message? Speak after the tone.", "machine"),
        ("Hi", "unknown"),
        ("", "unknown"),
        ("   ", "unknown"),
        ("Thank you for calling Acme Corp", "unknown"),
    ],
)
def test_the_words_of_a_greeting_tell_who_answered(text: str, who: str) -> None:
    assert classify_greeting(text) == who
    # Some speech-to-text services write U+2019 for the apostrophe.
    assert classify_greeting(text.replace("'", "\u2019")) == who


# ── Behind a phone that asks who is calling ───────────────────────


@pytest.mark.parametrize(
    ("text", "who"),
    [
        ("Hi you've reached John, leave a message after the beep", "machine"),
        ("The person you are trying to reach is not available", "machine"),
        ("Hello? Who is this?", "human"),
    ],
)
async def test_the_greeting_after_the_screening_is_judged(text: str, who: str) -> None:
    bus = EventBus()
    received: list[VoicemailDetected] = []
    bus.subscribe(VoicemailDetected, received.append)
    detector = PostScreeningVoicemailDetector(bus)
    detector.start()
    detector.activate()
    try:
        await bus.emit(STTFinal(text=text))
        assert [event.result for event in received] == [who]
    finally:
        detector.stop()


async def test_stopping_ends_the_wait_for_the_greeting() -> None:
    detector = PostScreeningVoicemailDetector(EventBus(), timeout_s=5.0)
    detector.start()
    detector.activate()
    (timeout,) = detector._timer_tasks.tasks()

    detector.stop()
    await asyncio.sleep(0)

    assert timeout.cancelled()
    assert detector._timer_tasks.empty


async def test_stopping_cancels_a_verdict_that_is_still_being_delivered() -> None:
    bus = EventBus()
    detector = PostScreeningVoicemailDetector(bus, timeout_s=0.01)
    delivery_started = asyncio.Event()
    allow_delivery_finish = asyncio.Event()
    delivered: list[VoicemailDetected] = []

    async def block_result(event: VoicemailDetected) -> None:
        delivery_started.set()
        await allow_delivery_finish.wait()
        delivered.append(event)

    bus.subscribe(VoicemailDetected, block_result)
    detector.start()
    detector.activate(call_sid="CA1")
    try:
        await asyncio.wait_for(delivery_started.wait(), timeout=0.5)

        detector.stop()
        allow_delivery_finish.set()
        await asyncio.sleep(0)

        assert delivered == []
        assert detector._timer_tasks.empty
    finally:
        detector.stop()


# ── The verdict and the greeting together ─────────────────────────

_MACHINE_GREETING = STTFinal(text="Hi you've reached John, leave a message")
_HUMAN_GREETING = STTFinal(text="Hello? Who is this?")


def _amd(result: str) -> VoicemailDetected:
    return VoicemailDetected(result=result, call_sid="CA1")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("prefer_stt", "signals", "outcome"),
    [
        (True, [_MACHINE_GREETING], ["machine"]),
        (True, [_amd("machine"), _MACHINE_GREETING], ["machine"]),
        (True, [_amd("human"), _MACHINE_GREETING], ["machine"]),
        (True, [_amd("machine"), _HUMAN_GREETING], ["human"]),
        (False, [_amd("human"), _MACHINE_GREETING], ["human"]),
        # A signal that could not decide never wins over one that could.
        (True, [_amd("unknown"), _MACHINE_GREETING], ["machine"]),
        (False, [_amd("unknown"), _MACHINE_GREETING], ["machine"]),
    ],
)
async def test_the_greeting_and_the_verdict_give_one_answer(
    prefer_stt: bool, signals: list[Any], outcome: list[str]
) -> None:
    bus = EventBus()
    fused: list[VoicemailDetected] = []
    classifier = STTAMDFusionClassifier(bus, prefer_stt=prefer_stt)
    classifier.start()
    bus.subscribe(VoicemailDetected, lambda e: fused.append(e) if e.source == "fusion" else None)
    try:
        await bus.emit(CallAnswered(call_sid="CA1"))
        for signal in signals:
            await bus.emit(signal)
        assert [event.result for event in fused] == outcome
        assert {event.call_sid for event in fused} == {"CA1"}
    finally:
        classifier.stop()


async def test_a_greeting_that_comes_late_still_decides_after_an_unknown_verdict() -> None:
    """The wait ends with "unknown", so that the call goes on. It must not be the last word."""
    bus = EventBus()
    fused: list[str] = []
    classifier = STTAMDFusionClassifier(bus, stt_timeout_s=0.01)
    classifier.start()
    bus.subscribe(
        VoicemailDetected, lambda e: fused.append(e.result) if e.source == "fusion" else None
    )
    try:
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(_amd("unknown"))
        await asyncio.sleep(0.05)
        assert fused == ["unknown"]
        await bus.emit(_MACHINE_GREETING)
        assert fused == ["unknown", "machine"]
    finally:
        classifier.stop()


async def test_the_verdict_counts_when_no_words_arrive() -> None:
    bus = EventBus()
    fused_results: list[VoicemailDetected] = []
    fused_delivered = asyncio.Event()
    classifier = STTAMDFusionClassifier(bus, stt_timeout_s=0.01)
    classifier.start()

    async def capture_fused(event: VoicemailDetected) -> None:
        if event.source != "fusion":
            return
        # The task that waited delivers the event. It must not cancel itself in _emit().
        await asyncio.sleep(0)
        fused_results.append(event)
        fused_delivered.set()

    bus.subscribe(VoicemailDetected, capture_fused)
    try:
        # AMD says machine but no STT arrives.
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(VoicemailDetected(result="machine", call_sid="CA1"))
        await asyncio.wait_for(fused_delivered.wait(), timeout=0.5)
        await asyncio.sleep(0)

        assert [(event.result, event.call_sid) for event in fused_results] == [("machine", "CA1")]
        assert classifier._tasks.empty
    finally:
        classifier.stop()


async def test_stopping_cancels_an_answer_that_is_still_being_delivered() -> None:
    bus = EventBus()
    classifier = STTAMDFusionClassifier(bus, stt_timeout_s=0.01)
    fusion_started = asyncio.Event()
    allow_fusion_finish = asyncio.Event()
    fused_results: list[VoicemailDetected] = []

    async def block_fused(event: VoicemailDetected) -> None:
        if event.source != "fusion":
            return
        fusion_started.set()
        await allow_fusion_finish.wait()
        fused_results.append(event)

    classifier.start()
    bus.subscribe(VoicemailDetected, block_fused)
    try:
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(VoicemailDetected(result="machine", call_sid="CA1"))
        await asyncio.wait_for(fusion_started.wait(), timeout=0.5)

        classifier.stop()
        allow_fusion_finish.set()
        await asyncio.sleep(0)

        assert fused_results == []
    finally:
        classifier.stop()


async def test_the_next_call_can_start_while_the_last_answer_is_delivered() -> None:
    bus = EventBus()
    classifier = STTAMDFusionClassifier(bus, stt_timeout_s=0.01)
    fused_call_sids: list[str] = []
    second_fused = asyncio.Event()

    async def start_next_call(event: VoicemailDetected) -> None:
        if event.source != "fusion" or event.call_sid != "CA1":
            return
        await bus.emit(CallInitiated(call_sid="CA2", to="+2", from_="+1"))
        await bus.emit(CallAnswered(call_sid="CA2"))
        await bus.emit(VoicemailDetected(result="machine", call_sid="CA2"))

    def record_fused(event: VoicemailDetected) -> None:
        if event.source != "fusion":
            return
        fused_call_sids.append(event.call_sid)
        if event.call_sid == "CA2":
            second_fused.set()

    classifier.start()
    bus.subscribe(VoicemailDetected, start_next_call)
    bus.subscribe(VoicemailDetected, record_fused)
    try:
        await bus.emit(CallInitiated(call_sid="CA1", to="+2", from_="+1"))
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(VoicemailDetected(result="machine", call_sid="CA1"))
        await asyncio.wait_for(second_fused.wait(), timeout=0.5)

        assert fused_call_sids == ["CA1", "CA2"]
    finally:
        classifier.stop()
