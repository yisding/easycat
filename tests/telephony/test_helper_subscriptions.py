"""Every telephony helper listens between ``start()`` and ``stop()``, and only then."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from easycat.events import EventBus
from easycat.telephony.call_state import OutboundCallStateMachine
from easycat.telephony.dtmf import DTMFAggregator
from easycat.telephony.ivr import IVRNavigator
from easycat.telephony.number_health import CallDispositionTracker, NumberHealthMonitor
from easycat.telephony.outbound import OutboundCallManager
from easycat.telephony.screening import CallScreeningDetector
from easycat.telephony.voicemail import (
    PostScreeningVoicemailDetector,
    STTAMDFusionClassifier,
    VoicemailDetector,
    VoicemailPolicyHandler,
)


def _call_manager(bus: EventBus) -> OutboundCallManager:
    return OutboundCallManager(bus, from_number="+15550100", client=MagicMock())


@pytest.mark.parametrize(
    "make_helper",
    [
        CallDispositionTracker,
        CallScreeningDetector,
        DTMFAggregator,
        IVRNavigator,
        NumberHealthMonitor,
        OutboundCallStateMachine,
        PostScreeningVoicemailDetector,
        STTAMDFusionClassifier,
        VoicemailDetector,
        VoicemailPolicyHandler,
        _call_manager,
    ],
)
async def test_helper_listens_only_while_it_is_started(
    make_helper: Callable[[EventBus], Any],
) -> None:
    bus = EventBus()

    def handlers() -> int:
        return sum(map(len, bus._handlers.values()))

    helper = make_helper(bus)
    assert handlers() == 0

    helper.start()
    started = handlers()
    assert started > 0
    helper.start()
    assert handlers() == started

    helper.stop()
    assert handlers() == 0
    helper.stop()

    helper.start()
    assert handlers() == started
    helper.stop()
