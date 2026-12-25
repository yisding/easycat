"""Servers that hold many conversations at once.

``VoiceApp.run`` starts them. A server config says where to listen and who may connect:
``BrowserServerConfig`` for a web page over WebRTC, ``WebSocketServerConfig`` for any
program, ``WebTransportServerConfig`` for a browser over HTTP/3, and
``TwilioServerConfig`` and ``TelnyxServerConfig`` for a phone number. Each server gives
every caller a session of their own.

To put EasyCat in a server of your own, use the parts: :class:`SessionManager`
owns the sessions, :class:`CapacityGate` limits and drains them, and
:class:`WebSocketSessionRuntime` runs one session per WebSocket connection.

A server module, and the optional SDK it needs, is imported only when it is
accessed, so ``import easycat.server`` stays light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from easycat._internal.auth import (
    AuthPolicy,
    AuthResult,
    BearerTokenAuth,
    authorized_bind,
    bearer_auth_from_env,
    enforce_bind_guard,
)
from easycat._internal.concurrency import RuntimeSupervisor
from easycat.server.capacity import CapacityGate

if TYPE_CHECKING:
    from easycat.config.servers import (
        run_webrtc_config_server,
        run_websocket_config_server,
        run_webtransport_config_server,
        serve_webrtc_config_sessions,
        serve_websocket_config_sessions,
        serve_webtransport_config_sessions,
    )
    from easycat.server.browser import WebRTCRoutes
    from easycat.server.config import (
        BrowserServerConfig,
        WebSocketServerConfig,
        WebTransportServerConfig,
    )
    from easycat.server.session_manager import SessionManager
    from easycat.server.supervisor import SessionAudioBroadcaster
    from easycat.server.websocket_runtime import (
        WebSocketSessionRuntime,
        cancel_handler_tasks,
        close_websocket_connections,
    )
    from easycat.telephony.telnyx_server import TelnyxServerConfig
    from easycat.telephony.twilio_server import TwilioServerConfig

__all__ = [
    "AuthPolicy",
    "AuthResult",
    "BearerTokenAuth",
    "BrowserServerConfig",
    "CapacityGate",
    "RuntimeSupervisor",
    "SessionAudioBroadcaster",
    "SessionManager",
    "TelnyxServerConfig",
    "TwilioServerConfig",
    "WebRTCRoutes",
    "WebSocketServerConfig",
    "WebSocketSessionRuntime",
    "WebTransportServerConfig",
    "authorized_bind",
    "bearer_auth_from_env",
    "cancel_handler_tasks",
    "close_websocket_connections",
    "enforce_bind_guard",
    "run_webrtc_config_server",
    "run_websocket_config_server",
    "run_webtransport_config_server",
    "serve_webrtc_config_sessions",
    "serve_websocket_config_sessions",
    "serve_webtransport_config_sessions",
]

_LAZY_ATTRS = {
    "BrowserServerConfig": "easycat.server.config",
    "SessionAudioBroadcaster": "easycat.server.supervisor",
    "SessionManager": "easycat.server.session_manager",
    "TelnyxServerConfig": "easycat.telephony.telnyx_server",
    "TwilioServerConfig": "easycat.telephony.twilio_server",
    "WebRTCRoutes": "easycat.server.browser",
    "WebSocketServerConfig": "easycat.server.config",
    "WebSocketSessionRuntime": "easycat.server.websocket_runtime",
    "WebTransportServerConfig": "easycat.server.config",
    "cancel_handler_tasks": "easycat.server.websocket_runtime",
    "close_websocket_connections": "easycat.server.websocket_runtime",
    "run_webrtc_config_server": "easycat.config.servers",
    "run_websocket_config_server": "easycat.config.servers",
    "run_webtransport_config_server": "easycat.config.servers",
    "serve_webrtc_config_sessions": "easycat.config.servers",
    "serve_websocket_config_sessions": "easycat.config.servers",
    "serve_webtransport_config_sessions": "easycat.config.servers",
}


def __getattr__(name: str) -> object:
    """Import a server module the first time one of its names is used."""
    try:
        module_name = _LAZY_ATTRS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
