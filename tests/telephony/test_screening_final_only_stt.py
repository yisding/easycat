"""A call screener must be noticed when the speech-to-text sends only finals.

Partials are optional for a provider: the example in ``docs/extending/stt.md`` sends none, and
``DeepgramSTTConfig(interim_results=False)`` turns them off. ``CallScreeningDetector`` looks for
the screener's prompt in partials alone. Without them it hears the prompt in the ``STTFinal``,
ignores it, and the configured ``screening_response`` is never spoken.
"""

from __future__ import annotations

import pytest

from easycat.events import (
    CallAnswered,
    CallInitiated,
    CallScreening,
    Event,
    EventBus,
    ScreeningResponse,
    STTFinal,
    STTPartial,
)
from easycat.telephony.call_state import OutboundCallState
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig
from easycat.telephony.wiring import create_telephony_helpers

_RESPONSE = "This is Sam from Acme, about your appointment."
_IOS_PROMPT = (
    "Hi, if you record your name and reason for calling, I'll see if this person is available."
)
_ANDROID_PROMPT = (
    "The person you're calling is using a screening service from Google. "
    "Go ahead and say your name and why you're calling."
)

_finals_only = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="CallScreeningDetector ignores a screening prompt that comes only as an STTFinal",
)


async def _answer_with(*heard: Event) -> tuple[OutboundCallState, list[str], list[str]]:
    """Answer an outbound call with ``heard``. Returns the state, screeners and responses."""
    bus = EventBus()
    screeners: list[str] = []
    responses: list[str] = []
    bus.subscribe(CallScreening, lambda event: screeners.append(event.platform))
    bus.subscribe(ScreeningResponse, lambda event: responses.append(event.text))
    config = TelephonyConfig(outbound=OutboundCallConfig(screening_response=_RESPONSE))
    telephony = create_telephony_helpers(bus, config)
    # Outside the tested claim, so not an AssertionError that the xfail would accept.
    if telephony.state_machine is None:
        raise RuntimeError("no state machine for outbound calls")
    for helper in telephony.helpers:
        helper.start()
    try:
        await bus.emit(CallInitiated(call_sid="CA1", to="+15550000000", from_="+15550000001"))
        await bus.emit(CallAnswered(call_sid="CA1"))
        for event in heard:
            await bus.emit(event)
        return telephony.state_machine.state, screeners, responses
    finally:
        for helper in reversed(telephony.helpers):
            helper.stop()


@pytest.mark.parametrize(
    "with_partials", [True, pytest.param(False, marks=_finals_only)], ids=["partials", "finals"]
)
@pytest.mark.parametrize(
    ("prompt", "platform"),
    [
        pytest.param(_IOS_PROMPT, "ios", id="ios"),
        pytest.param(_ANDROID_PROMPT, "android", id="android"),
    ],
)
async def test_a_screener_is_answered(prompt: str, platform: str, with_partials: bool) -> None:
    final = STTFinal(text=prompt)
    heard = [STTPartial(text=prompt), final] if with_partials else [final]

    state, screeners, responses = await _answer_with(*heard)

    assert (state, screeners, responses) == (
        OutboundCallState.SCREENING,
        [platform],
        [_RESPONSE],
    )


async def test_a_person_heard_only_in_finals_is_not_a_screener() -> None:
    state, screeners, responses = await _answer_with(STTFinal(text="Hello? Who is this?"))

    assert (state, screeners, responses) == (OutboundCallState.HUMAN, [], [])
