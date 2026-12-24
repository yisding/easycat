"""Every built-in transport must run every lifecycle scenario."""

from __future__ import annotations

import pytest

from easycat.session._build import _transport_factories
from tests._lifecycle.transports import (
    ALL_TRANSPORT_LIFECYCLE_SCENARIOS,
    TransportLifecycleScenarioSuite,
)
from tests.transports import test_lifecycle_scenarios_local_websocket as local_websocket
from tests.transports import test_lifecycle_scenarios_telnyx as telnyx
from tests.transports import test_lifecycle_scenarios_twilio as twilio
from tests.transports import test_lifecycle_scenarios_webrtc as webrtc
from tests.transports import test_lifecycle_scenarios_webtransport as webtransport

SUITES: dict[str, type[TransportLifecycleScenarioSuite]] = {
    "Local": local_websocket.TestLocalTransportLifecycleScenarios,
    "Telnyx": telnyx.TestTelnyxTransportLifecycleScenarios,
    "Twilio": twilio.TestTwilioTransportLifecycleScenarios,
    "WebRTC": webrtc.TestWebRTCTransportLifecycleScenarios,
    "WebSocket": local_websocket.TestWebSocketTransportLifecycleScenarios,
    "WebTransport": webtransport.TestWebTransportLifecycleScenarios,
}


def test_every_configurable_transport_has_a_lifecycle_suite() -> None:
    assert set(SUITES) == {
        config_type.__name__.removesuffix("TransportConfig")
        for config_type in _transport_factories()
    }


@pytest.mark.parametrize("transport", SUITES)
def test_transport_runs_every_scenario(transport: str) -> None:
    suite = SUITES[transport]

    assert suite.applicable_scenarios == ALL_TRANSPORT_LIFECYCLE_SCENARIOS
    for scenario in suite.applicable_scenarios:
        assert callable(getattr(suite, f"test_{scenario}"))
