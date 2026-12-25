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

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat._internal.auth import AuthPolicy as AuthPolicy
    from easycat._internal.auth import AuthResult as AuthResult
    from easycat._internal.auth import BearerTokenAuth as BearerTokenAuth
    from easycat._internal.auth import authorized_bind as authorized_bind
    from easycat._internal.auth import bearer_auth_from_env as bearer_auth_from_env
    from easycat._internal.auth import enforce_bind_guard as enforce_bind_guard
    from easycat._internal.concurrency import RuntimeSupervisor as RuntimeSupervisor
    from easycat.config.servers import run_webrtc_config_server as run_webrtc_config_server
    from easycat.config.servers import run_websocket_config_server as run_websocket_config_server
    from easycat.config.servers import (
        run_webtransport_config_server as run_webtransport_config_server,
    )
    from easycat.config.servers import serve_webrtc_config_sessions as serve_webrtc_config_sessions
    from easycat.config.servers import (
        serve_websocket_config_sessions as serve_websocket_config_sessions,
    )
    from easycat.config.servers import (
        serve_webtransport_config_sessions as serve_webtransport_config_sessions,
    )
    from easycat.server.browser import WebRTCRoutes as WebRTCRoutes
    from easycat.server.capacity import CapacityGate as CapacityGate
    from easycat.server.config import BrowserServerConfig as BrowserServerConfig
    from easycat.server.config import WebSocketServerConfig as WebSocketServerConfig
    from easycat.server.config import WebTransportServerConfig as WebTransportServerConfig
    from easycat.server.session_manager import SessionManager as SessionManager
    from easycat.server.supervisor import SessionAudioBroadcaster as SessionAudioBroadcaster
    from easycat.server.websocket_runtime import WebSocketSessionRuntime as WebSocketSessionRuntime
    from easycat.server.websocket_runtime import cancel_handler_tasks as cancel_handler_tasks
    from easycat.server.websocket_runtime import (
        close_websocket_connections as close_websocket_connections,
    )
    from easycat.telephony.telnyx_server import TelnyxServerConfig as TelnyxServerConfig
    from easycat.telephony.twilio_server import TwilioServerConfig as TwilioServerConfig
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
            "AuthPolicy": "easycat._internal.auth",
            "AuthResult": "easycat._internal.auth",
            "BearerTokenAuth": "easycat._internal.auth",
            "BrowserServerConfig": "easycat.server.config",
            "CapacityGate": "easycat.server.capacity",
            "RuntimeSupervisor": "easycat._internal.concurrency",
            "SessionAudioBroadcaster": "easycat.server.supervisor",
            "SessionManager": "easycat.server.session_manager",
            "TelnyxServerConfig": "easycat.telephony.telnyx_server",
            "TwilioServerConfig": "easycat.telephony.twilio_server",
            "WebRTCRoutes": "easycat.server.browser",
            "WebSocketServerConfig": "easycat.server.config",
            "WebSocketSessionRuntime": "easycat.server.websocket_runtime",
            "WebTransportServerConfig": "easycat.server.config",
            "authorized_bind": "easycat._internal.auth",
            "bearer_auth_from_env": "easycat._internal.auth",
            "cancel_handler_tasks": "easycat.server.websocket_runtime",
            "close_websocket_connections": "easycat.server.websocket_runtime",
            "enforce_bind_guard": "easycat._internal.auth",
            "run_webrtc_config_server": "easycat.config.servers",
            "run_websocket_config_server": "easycat.config.servers",
            "run_webtransport_config_server": "easycat.config.servers",
            "serve_webrtc_config_sessions": "easycat.config.servers",
            "serve_websocket_config_sessions": "easycat.config.servers",
            "serve_webtransport_config_sessions": "easycat.config.servers",
        },
    )
