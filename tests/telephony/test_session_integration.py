"""The telephony helpers that a session gets, and how they work together on one bus."""

from __future__ import annotations

from dataclasses import replace

import pytest

from easycat.events import (
    CallAnswered,
    CallScreening,
    EventBus,
    STTFinal,
    STTPartial,
)
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig
from easycat.telephony.ivr import IVRAction, IVRNavigator


async def _wait_agent(_ctx: dict) -> dict:
    return {"action": "wait"}


_OUTBOUND_HELPERS = {
    "OutboundCallStateMachine",
    "CallScreeningDetector",
    "STTAMDFusionClassifier",
    "PostScreeningVoicemailDetector",
}
_EVERY_HELPER = {"DTMFAggregator", "IVRNavigator", *_OUTBOUND_HELPERS}
_OUTBOUND = OutboundCallConfig(from_number="+15551234567")


@pytest.mark.parametrize(
    ("config", "present"),
    [
        pytest.param(None, set(), id="no-telephony"),
        pytest.param(
            TelephonyConfig(enable_dtmf_aggregator=True),
            {"DTMFAggregator"},
            id="keys",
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
