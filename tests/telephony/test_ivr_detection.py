"""Which prompts EasyCat takes for the menu of a phone system."""

from __future__ import annotations

import pytest

from easycat.events import CallAnswered, CallRinging, EventBus, STTFinal
from easycat.telephony.call_state import OutboundCallState, OutboundCallStateMachine
from easycat.telephony.ivr import classify_ivr_prompt, detect_human_after_ivr


@pytest.mark.parametrize(
    "text",
    [
        "Press 1 for sales.",
        "Press 1 for sales, 2 for support",
        "To speak with billing, press 2.",
        "Press 0 to speak to an operator.",
        "Dial 9 for an outside line.",
        "Say billing or sales",
        "If you know your party's extension, dial it now",
        "You have a call. Press 1 to accept",
        # Some STT providers write the key as a word.
        "Press one for sales.",
        "Press one for sales. Press two for support.",
        "To speak with billing, press two.",
        "Press zero to speak to an operator.",
        "Dial nine for an outside line.",
        "To repeat this menu, press star.",
        # An announcement comes before the menu.
        "Thank you for calling Acme. This call may be recorded. Press 1 for sales.",
        "Your call is important to us. For billing, press 3.",
        "Please hold while we connect you. If you know your party's extension, dial it now.",
    ],
)
def test_a_menu(text: str) -> None:
    assert classify_ivr_prompt(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Hello, how can I help you?",
        "Don't press me on that one.",
        "The press release is on our website.",
        "Just press one of the buttons.",
        "This call may be monitored for quality",
        "Please hold while we connect your call",
        # "press" or "dial" is only the end of a word before some number.
        "Thank you for calling Express 24 Pharmacy, this is Dana speaking.",
        "Good morning, Xpress 1 Urgent Care, how may I help you?",
        "Hi, I just tried to redial 3 times, who is this?",
    ],
)
def test_not_a_menu(text: str) -> None:
    assert classify_ivr_prompt(text) is False


def test_a_person_after_the_menu() -> None:
    assert detect_human_after_ivr("Hi, this is John, how can I help you?") is True
    assert detect_human_after_ivr("Press 1 for sales") is False


@pytest.mark.parametrize("expect_fused_voicemail", [False, True])
@pytest.mark.parametrize("prompt", ["Press 1 for sales.", "Press one for sales."])
async def test_a_menu_decides_who_answered(prompt: str, expect_fused_voicemail: bool) -> None:
    """The second prompt is short enough to pass for a person."""
    bus = EventBus()
    machine = OutboundCallStateMachine(
        bus, classification_timeout_s=60, expect_fused_voicemail=expect_fused_voicemail
    )
    machine.start()
    try:
        await bus.emit(CallRinging(call_sid="CA1"))
        await bus.emit(CallAnswered(call_sid="CA1"))
        assert machine.state == OutboundCallState.CLASSIFYING

        await bus.emit(STTFinal(text=prompt))

        assert machine.state == OutboundCallState.IVR
    finally:
        machine.stop()
