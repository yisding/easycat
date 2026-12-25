"""Contract tests for centralized lifecycle-budget defaults."""

from easycat._internal.teardown_budgets import (
    SERVER_DRAIN_TIMEOUT_S,
    SERVER_FORCE_SHUTDOWN_TIMEOUT_S,
    STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
)
from easycat.server import (
    BrowserServerConfig,
    TelnyxServerConfig,
    TwilioServerConfig,
    WebSocketServerConfig,
)
from easycat.transports.webtransport import WebTransportTransportConfig


def test_server_configurations_draw_unchanged_lifecycle_defaults_from_policy() -> None:
    for config in (TwilioServerConfig(), TelnyxServerConfig(), WebSocketServerConfig()):
        assert config.drain_timeout_s == SERVER_DRAIN_TIMEOUT_S
        assert config.force_shutdown_timeout_s == SERVER_FORCE_SHUTDOWN_TIMEOUT_S

    assert (
        WebTransportTransportConfig().force_shutdown_timeout_s == SERVER_FORCE_SHUTDOWN_TIMEOUT_S
    )
    browser = BrowserServerConfig()
    assert browser.drain_timeout_s == SERVER_DRAIN_TIMEOUT_S
    assert browser.force_shutdown_timeout_s == STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S
