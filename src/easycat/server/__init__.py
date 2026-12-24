"""Servers that hold many conversations at once.

Each ``serve_*`` coroutine, and its blocking ``run_*`` twin, answers one kind of
client and builds one session per caller: the browser over WebRTC, any program
over WebSocket, or a browser over WebTransport. The Twilio and Telnyx phone
servers live in :mod:`easycat.telephony` and use the same capacity, drain, health
and token code.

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
    from easycat.server.browser import (
        WebRTCRoutes,
        run_webrtc_config_server,
        serve_webrtc_config_sessions,
    )
    from easycat.server.session_manager import SessionManager
    from easycat.server.supervisor import SessionAudioBroadcaster
    from easycat.server.websocket import (
        run_websocket_config_server,
        serve_websocket_config_sessions,
        serve_websocket_sessions,
    )
    from easycat.server.websocket_runtime import (
        WebSocketSessionRuntime,
        cancel_handler_tasks,
        close_websocket_connections,
    )
    from easycat.server.webtransport import (
        run_webtransport_config_server,
        serve_webtransport_config_sessions,
    )

__all__ = [
    "AuthPolicy",
    "AuthResult",
    "BearerTokenAuth",
    "CapacityGate",
    "RuntimeSupervisor",
    "SessionAudioBroadcaster",
    "SessionManager",
    "WebRTCRoutes",
    "WebSocketSessionRuntime",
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
    "serve_websocket_sessions",
    "serve_webtransport_config_sessions",
]

_LAZY_ATTRS = {
    "SessionAudioBroadcaster": "easycat.server.supervisor",
    "SessionManager": "easycat.server.session_manager",
    "WebSocketSessionRuntime": "easycat.server.websocket_runtime",
    "cancel_handler_tasks": "easycat.server.websocket_runtime",
    "close_websocket_connections": "easycat.server.websocket_runtime",
    "WebRTCRoutes": "easycat.server.browser",
    "run_webrtc_config_server": "easycat.server.browser",
    "serve_webrtc_config_sessions": "easycat.server.browser",
    "run_websocket_config_server": "easycat.server.websocket",
    "serve_websocket_config_sessions": "easycat.server.websocket",
    "serve_websocket_sessions": "easycat.server.websocket",
    "run_webtransport_config_server": "easycat.server.webtransport",
    "serve_webtransport_config_sessions": "easycat.server.webtransport",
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
