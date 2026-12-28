"""A name must not turn a person's greeting into a recording.

``classify_greeting`` takes a question such as "how can I help" as proof of a person, unless
the greeting also has a word of a recording ("tone", "press "). It looks for these words
inside longer ones too, so "You've reached Blackstone Dental, how can I help you?" loses its
question to the "tone" in "Blackstone", and "you've reached" makes it a machine.
"""

from __future__ import annotations

import pytest

from easycat.events import (
    CallAnswered,
    CallInitiated,
    EventBus,
    STTFinal,
    VoicemailDetected,
)
from easycat.telephony.call_state import OutboundCallState
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig
from easycat.telephony.voicemail import classify_greeting
from easycat.telephony.wiring import create_telephony_helpers

_inside_a_name = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="classify_greeting finds recording words inside longer words",
)

# The first name is the control: it holds no recording word, and passes today.
_company = pytest.mark.parametrize(
    "company",
    [
        "Acme Dental",
        pytest.param("Blackstone Dental", marks=_inside_a_name),
        pytest.param("Express Plumbing", marks=_inside_a_name),
    ],
)


@_company
def test_a_receptionist_is_a_person_whatever_the_company_is_called(company: str) -> None:
    assert classify_greeting(f"You've reached {company}, how can I help you?") == "human"


@pytest.mark.parametrize(
    "greeting",
    [
        "You've reached Acme Dental. How can I help you? Speak after the tone.",
        "You've reached Acme Dental. Who is calling? Leave your name at the beep.",
        "You've reached Acme. How can I help you? Press 1 for sales.",
    ],
)
def test_a_recording_word_of_its_own_still_means_a_machine(greeting: str) -> None:
    assert classify_greeting(greeting) == "machine"


@_company
async def test_a_receptionist_is_not_sent_to_voicemail(company: str) -> None:
    """The words win over the phone provider, so its correct "human" does not help."""
    bus = EventBus()
    telephony = create_telephony_helpers(bus, TelephonyConfig(outbound=OutboundCallConfig()))
    # Outside the tested claim, so not an AssertionError that the xfail would accept.
    if telephony.state_machine is None:
        raise RuntimeError("no state machine for outbound calls")
    for helper in telephony.helpers:
        helper.start()
    try:
        await bus.emit(CallInitiated(call_sid="CA1", to="+15550000000", from_="+15550000001"))
        await bus.emit(CallAnswered(call_sid="CA1"))
        await bus.emit(VoicemailDetected(result="human", call_sid="CA1"))
        await bus.emit(STTFinal(text=f"You've reached {company}, how can I help you?"))

        assert telephony.state_machine.state is OutboundCallState.HUMAN
    finally:
        for helper in reversed(telephony.helpers):
            helper.stop()
