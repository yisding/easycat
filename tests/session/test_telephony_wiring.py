"""``TelephonyConfig``: the helpers and action executors that a session gets from it."""

from __future__ import annotations

from typing import Any

import pytest

from easycat import TelephonyConfig
from easycat.events import DTMFAggregated
from easycat.session.media_output import SessionMediaOutput
from easycat.telephony.config import OutboundCallConfig
from easycat.telephony.dtmf import emit_twilio_dtmf
from easycat.telephony.ivr import DTMFDelivery, InBandDTMFDelivery, IVRNavigator
from easycat.telephony.session_actions import (
    TelnyxSessionActionConfig,
    TelnyxSessionActionExecutor,
    TwilioSessionActionConfig,
    TwilioSessionActionExecutor,
)
from tests._sessions import make_session


async def test_pressed_digits_are_collected_while_the_session_runs() -> None:
    session = make_session(telephony=TelephonyConfig(enable_dtmf_aggregator=True))
    collected: list[str] = []
    session.on(DTMFAggregated, lambda event: collected.append(event.sequence))

    async def press(digits: str) -> None:
        for digit in digits:
            await emit_twilio_dtmf({"event": "dtmf", "dtmf": {"digit": digit}}, session.event_bus)

    async with session:
        await press("1#")
        assert collected == ["1#"]

    await press("2#")
    assert collected == ["1#"]


def test_each_provider_can_carry_out_actions_on_the_call() -> None:
    twilio = TwilioSessionActionConfig(account_sid="AC123", auth_token="secret")
    telnyx = TelnyxSessionActionConfig(api_key="key", sms_from_number="+15550001111")

    session = make_session(telephony=TelephonyConfig(twilio_actions=twilio, telnyx_actions=telnyx))

    kinds = [type(executor) for executor in session._action_runner.executors]
    assert TwilioSessionActionExecutor in kinds
    assert TelnyxSessionActionExecutor in kinds


def test_telnyx_actions_must_be_settings() -> None:
    with pytest.raises(ValueError, match="telnyx_actions must be a TelnyxSessionActionConfig"):
        TelephonyConfig(telnyx_actions=object())  # type: ignore[arg-type]


def test_an_ivr_menu_is_answered_with_tones_on_the_call_of_the_session() -> None:
    async def press_one(_context: dict[str, Any]) -> dict[str, str]:
        return {"action": "dtmf", "digits": "1"}

    shared = DTMFDelivery()
    outbound = OutboundCallConfig(
        from_number="+15550000002", ivr_agent_callback=press_one, ivr_dtmf_delivery=shared
    )

    session = make_session(telephony=TelephonyConfig(outbound=outbound))

    [navigator] = [h for h in session.telephony.helpers if isinstance(h, IVRNavigator)]
    delivery = navigator._dtmf_delivery
    assert isinstance(delivery, InBandDTMFDelivery)
    assert isinstance(delivery._output, SessionMediaOutput)
    assert delivery._output.session is session
    # The one in the settings belongs to every call, so no call may write to it.
    assert shared.call_sid == ""
