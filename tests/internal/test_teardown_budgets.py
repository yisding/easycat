"""Contract tests for centralized lifecycle-budget defaults."""

import pytest

from easycat._internal.teardown_budgets import (
    SERVER_DRAIN_TIMEOUT_S,
    SERVER_FORCE_SHUTDOWN_TIMEOUT_S,
    STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
)
from easycat.server import BrowserServerConfig, TwilioServerConfig, WebSocketServerConfig
from easycat.telephony.twilio_app import TwilioAppSettings, twilio_app_settings_from_env
from easycat.transports.websocket import (
    WebSocketSessionServerConfig,
    websocket_session_server_config_from_env,
)
from easycat.transports.webtransport import WebTransportTransportConfig


def test_server_configurations_draw_unchanged_lifecycle_defaults_from_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configurations = (
        TwilioServerConfig(),
        WebSocketServerConfig(),
        TwilioAppSettings(stream_url="wss://example.invalid/media"),
        twilio_app_settings_from_env(environ={"TWILIO_STREAM_URL": "wss://example.invalid/media"}),
        WebSocketSessionServerConfig(),
    )
    for config in configurations:
        assert config.drain_timeout_s == SERVER_DRAIN_TIMEOUT_S
        assert config.force_shutdown_timeout_s == SERVER_FORCE_SHUTDOWN_TIMEOUT_S

    env_prefix = "EASYCAT_TEST_TEARDOWN_BUDGET"
    for suffix in ("DRAIN_TIMEOUT_S", "FORCE_SHUTDOWN_TIMEOUT_S"):
        monkeypatch.delenv(f"{env_prefix}_{suffix}", raising=False)
    websocket_env_config = websocket_session_server_config_from_env(prefix=env_prefix)
    assert websocket_env_config.drain_timeout_s == SERVER_DRAIN_TIMEOUT_S
    assert websocket_env_config.force_shutdown_timeout_s == SERVER_FORCE_SHUTDOWN_TIMEOUT_S

    assert (
        WebTransportTransportConfig().force_shutdown_timeout_s == SERVER_FORCE_SHUTDOWN_TIMEOUT_S
    )
    browser = BrowserServerConfig()
    assert browser.drain_timeout_s == SERVER_DRAIN_TIMEOUT_S
    assert browser.force_shutdown_timeout_s == STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S
