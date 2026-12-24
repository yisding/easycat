"""Servers that hold many conversations at once.

Each ``serve_*`` coroutine, and its blocking ``run_*`` twin, answers one kind of
client and builds one session per caller: the browser over WebRTC, any program
over WebSocket, or a browser over WebTransport. The Twilio and Telnyx phone
servers live in :mod:`easycat.telephony` and use the same capacity, drain, health
and token code.

A server module, and the optional SDK it needs, is imported only when it is
accessed, so ``import easycat.server`` stays light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from easycat.server._capacity import CapacityGate
from easycat.server.auth import (
    AuthPolicy,
    AuthResult,
    BearerTokenAuth,
    authorized_bind,
    bearer_auth_from_env,
    enforce_bind_guard,
)

if TYPE_CHECKING:
    from easycat.server.webrtc_routes import (
        WebRTCRoutes,
        run_webrtc_config_server,
        serve_webrtc_config_sessions,
    )
    from easycat.server.websocket import (
        run_websocket_config_server,
        serve_websocket_config_sessions,
        serve_websocket_sessions,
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
    "WebRTCRoutes",
    "authorized_bind",
    "bearer_auth_from_env",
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
    "WebRTCRoutes": "easycat.server.webrtc_routes",
    "run_webrtc_config_server": "easycat.server.webrtc_routes",
    "serve_webrtc_config_sessions": "easycat.server.webrtc_routes",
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
