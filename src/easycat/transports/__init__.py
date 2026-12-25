"""How audio gets in and out: one class per kind of connection.

``local`` is this computer's microphone and speaker. ``webrtc``, ``websocket`` and
``webtransport`` reach a browser or another program, and ``twilio`` and ``telnyx`` carry
the audio of a phone call. The servers that give each connection a session live in
:mod:`easycat.server` and :mod:`easycat.telephony`.

To write your own, start from ``docs/extending/transport.md``. ``base`` has the parts:
:class:`AudioQueueMixin` queues incoming audio and :class:`ServerTransportBase` hosts a
WebSocket server. ``limits`` caps what a peer may send, and ``pacing`` keeps a sender
from running ahead of the listener.

A transport is imported only when it is accessed, so that a bot on the local microphone
never loads the others.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_LAZY_ATTR: dict[str, str] = {
    "AudioQueueMixin": "easycat.transports.base",
    "ServerTransportBase": "easycat.transports.base",
    "TransportDegraded": "easycat.events",
    "LocalTransport": "easycat.transports.local",
    "LocalTransportConfig": "easycat.transports.local",
    "TelnyxTransport": "easycat.transports.telnyx",
    "TelnyxTransportConfig": "easycat.transports.telnyx",
    "TelnyxConnectionTransport": "easycat.transports.telnyx",
    "TwilioTransport": "easycat.transports.twilio",
    "TwilioTransportConfig": "easycat.transports.twilio",
    "TwilioConnectionTransport": "easycat.transports.twilio",
    "StreamTokenContext": "easycat.transports.twilio",
    "TwilioStreamTokenStore": "easycat.transports.twilio",
    "twilio_websocket_signature_process_request": "easycat.transports.twilio",
    "TWILIO_STREAM_TOKEN_PARAMETER": "easycat.transports.twilio",
    "ICEServer": "easycat.transports.webrtc_config",
    "WebRTCTransport": "easycat.transports.webrtc",
    "WebRTCTransportConfig": "easycat.transports.webrtc_config",
    "webrtc_ice_servers_from_env": "easycat.transports.webrtc_config",
    "webrtc_transport_config_from_env": "easycat.transports.webrtc_config",
    "WebSocketTransport": "easycat.transports.websocket",
    "WebSocketTransportConfig": "easycat.transports.websocket",
    "WebSocketConnectionTransport": "easycat.transports.websocket",
    "WebSocketSessionServerConfig": "easycat.transports.websocket",
    "websocket_session_server_config_from_env": "easycat.transports.websocket",
    "WebTransportTransport": "easycat.transports.webtransport",
    "WebTransportTransportConfig": "easycat.transports.webtransport",
    "WebTransportConnectionTransport": "easycat.transports.webtransport",
    "WebTransportServer": "easycat.transports.webtransport",
}

__all__ = sorted(_LAZY_ATTR)  # noqa: PLE0605 exports are generated from the public registry


if TYPE_CHECKING:
    from easycat.events import TransportDegraded
    from easycat.transports.base import AudioQueueMixin, ServerTransportBase
    from easycat.transports.local import LocalTransport, LocalTransportConfig
    from easycat.transports.telnyx import (
        TelnyxConnectionTransport,
        TelnyxTransport,
        TelnyxTransportConfig,
    )
    from easycat.transports.twilio import (
        TWILIO_STREAM_TOKEN_PARAMETER,
        StreamTokenContext,
        TwilioConnectionTransport,
        TwilioStreamTokenStore,
        TwilioTransport,
        TwilioTransportConfig,
        twilio_websocket_signature_process_request,
    )
    from easycat.transports.webrtc import WebRTCTransport
    from easycat.transports.webrtc_config import (
        ICEServer,
        WebRTCTransportConfig,
        webrtc_ice_servers_from_env,
        webrtc_transport_config_from_env,
    )
    from easycat.transports.websocket import (
        WebSocketConnectionTransport,
        WebSocketSessionServerConfig,
        WebSocketTransport,
        WebSocketTransportConfig,
        websocket_session_server_config_from_env,
    )
    from easycat.transports.webtransport import (
        WebTransportConnectionTransport,
        WebTransportServer,
        WebTransportTransport,
        WebTransportTransportConfig,
    )


def __getattr__(name: str):  # PEP 562
    """Lazy re-export dispatcher. Runs once per attribute per process."""
    try:
        module_path = _LAZY_ATTR[name]
    except KeyError:
        raise AttributeError(f"module 'easycat.transports' has no attribute {name!r}") from None
    module = importlib.import_module(module_path)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(list(globals()) + list(_LAZY_ATTR)))
