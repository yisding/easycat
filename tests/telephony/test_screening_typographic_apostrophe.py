"""Screening prompts must match when STT writes a typographic apostrophe.

A transcript can hold U+2019 for the apostrophe. ``classify_greeting`` folds it to ``'``
before it compares, but ``match_screening_platform`` and ``is_conversational`` do not. A
prompt that only a pattern with an apostrophe matches is then missed, and a short follow-up
question of the screener is taken for a person.
"""

from __future__ import annotations

import pytest

from easycat.events import (
    CallAnswered,
    CallInitiated,
    CallScreening,
    EventBus,
    STTFinal,
    STTPartial,
)
from easycat.telephony.call_state import OutboundCallState, OutboundCallStateMachine
from easycat.telephony.screening import (
    CallScreeningDetector,
    is_conversational,
    match_screening_platform,
    screening_patterns_for_languages,
)

_CARRIER_PROMPT = "Ce numéro n'accepte pas les appels non identifiés"
_ANDROID_PROMPT = "Bonjour, vous utilisez le filtrage d'appels de Google"
_ENGLISH_QUESTION = "What's the reason for your call today?"

# The ASCII spelling is the control: it passes today.
_apostrophe = pytest.mark.parametrize(
    "apostrophe",
    [
        pytest.param("'", id="ascii"),
        pytest.param(
            "\u2019",
            id="typographic",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="call screening does not fold typographic apostrophes",
            ),
        ),
    ],
)


@_apostrophe
@pytest.mark.parametrize(
    ("prompt", "platform"),
    [(_CARRIER_PROMPT, "carrier"), (_ANDROID_PROMPT, "android")],
    ids=["carrier", "android"],
)
def test_prompt_matches_its_platform(prompt: str, platform: str, apostrophe: str) -> None:
    patterns = screening_patterns_for_languages(["fr"])

    assert match_screening_platform(prompt.replace("'", apostrophe), patterns) == platform


@_apostrophe
def test_screening_question_is_not_a_person(apostrophe: str) -> None:
    # The default English patterns: "what's" opens a question of a screening assistant.
    assert not is_conversational(_ENGLISH_QUESTION.replace("'", apostrophe))


@_apostrophe
async def test_screening_prompt_is_reported(apostrophe: str) -> None:
    bus = EventBus()
    screenings: list[CallScreening] = []
    bus.subscribe(CallScreening, screenings.append)
    detector = CallScreeningDetector(bus, patterns=screening_patterns_for_languages(["fr"]))
    detector.start()
    try:
        await bus.emit(CallInitiated(call_sid="CA1", to="+33100000000", from_="+33100000001"))
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(STTPartial(text=_CARRIER_PROMPT.replace("'", apostrophe)))

        assert [event.platform for event in screenings] == ["carrier"]
    finally:
        detector.stop()


@_apostrophe
async def test_follow_up_question_keeps_the_call_in_screening(apostrophe: str) -> None:
    bus = EventBus()
    # As ``create_telephony_helpers`` builds it, with the default English patterns.
    machine = OutboundCallStateMachine(bus, expect_fused_voicemail=True)
    machine.start()
    try:
        await bus.emit(CallInitiated(call_sid="CA1", to="+15550000000", from_="+15550000001"))
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(CallScreening(call_sid="CA1", platform="ios"))
        # Outside the tested claim, so not an AssertionError that the xfail would accept.
        if machine.state is not OutboundCallState.SCREENING:
            raise RuntimeError(f"the call is not being screened: {machine.state}")

        await bus.emit(STTFinal(text=_ENGLISH_QUESTION.replace("'", apostrophe)))

        assert machine.state is OutboundCallState.SCREENING
    finally:
        machine.stop()
