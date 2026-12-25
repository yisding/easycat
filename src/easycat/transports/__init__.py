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

from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat.events import TransportDegraded as TransportDegraded
    from easycat.transports.base import AudioQueueMixin as AudioQueueMixin
    from easycat.transports.base import ServerTransportBase as ServerTransportBase
    from easycat.transports.local import LocalTransport as LocalTransport
    from easycat.transports.local import LocalTransportConfig as LocalTransportConfig
    from easycat.transports.telnyx import TelnyxConnectionTransport as TelnyxConnectionTransport
    from easycat.transports.telnyx import TelnyxTransport as TelnyxTransport
    from easycat.transports.telnyx import TelnyxTransportConfig as TelnyxTransportConfig
    from easycat.transports.twilio import (
        TWILIO_STREAM_TOKEN_PARAMETER as TWILIO_STREAM_TOKEN_PARAMETER,
    )
    from easycat.transports.twilio import StreamTokenContext as StreamTokenContext
    from easycat.transports.twilio import TwilioConnectionTransport as TwilioConnectionTransport
    from easycat.transports.twilio import TwilioStreamTokenStore as TwilioStreamTokenStore
    from easycat.transports.twilio import TwilioTransport as TwilioTransport
    from easycat.transports.twilio import TwilioTransportConfig as TwilioTransportConfig
    from easycat.transports.twilio import (
        twilio_websocket_signature_process_request as twilio_websocket_signature_process_request,
    )
    from easycat.transports.webrtc import WebRTCTransport as WebRTCTransport
    from easycat.transports.webrtc_config import ICEServer as ICEServer
    from easycat.transports.webrtc_config import WebRTCTransportConfig as WebRTCTransportConfig
    from easycat.transports.webrtc_config import (
        webrtc_ice_servers_from_env as webrtc_ice_servers_from_env,
    )
    from easycat.transports.webrtc_config import (
        webrtc_transport_config_from_env as webrtc_transport_config_from_env,
    )
    from easycat.transports.websocket import (
        WebSocketConnectionTransport as WebSocketConnectionTransport,
    )
    from easycat.transports.websocket import (
        WebSocketSessionServerConfig as WebSocketSessionServerConfig,
    )
    from easycat.transports.websocket import WebSocketTransport as WebSocketTransport
    from easycat.transports.websocket import WebSocketTransportConfig as WebSocketTransportConfig
    from easycat.transports.websocket import (
        websocket_session_server_config_from_env as websocket_session_server_config_from_env,
    )
    from easycat.transports.webtransport import (
        WebTransportConnectionTransport as WebTransportConnectionTransport,
    )
    from easycat.transports.webtransport import WebTransportServer as WebTransportServer
    from easycat.transports.webtransport import WebTransportTransport as WebTransportTransport
    from easycat.transports.webtransport import (
        WebTransportTransportConfig as WebTransportTransportConfig,
    )
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
            "AudioQueueMixin": "easycat.transports.base",
            "ICEServer": "easycat.transports.webrtc_config",
            "LocalTransport": "easycat.transports.local",
            "LocalTransportConfig": "easycat.transports.local",
            "ServerTransportBase": "easycat.transports.base",
            "StreamTokenContext": "easycat.transports.twilio",
            "TWILIO_STREAM_TOKEN_PARAMETER": "easycat.transports.twilio",
            "TelnyxConnectionTransport": "easycat.transports.telnyx",
            "TelnyxTransport": "easycat.transports.telnyx",
            "TelnyxTransportConfig": "easycat.transports.telnyx",
            "TransportDegraded": "easycat.events",
            "TwilioConnectionTransport": "easycat.transports.twilio",
            "TwilioStreamTokenStore": "easycat.transports.twilio",
            "TwilioTransport": "easycat.transports.twilio",
            "TwilioTransportConfig": "easycat.transports.twilio",
            "WebRTCTransport": "easycat.transports.webrtc",
            "WebRTCTransportConfig": "easycat.transports.webrtc_config",
            "WebSocketConnectionTransport": "easycat.transports.websocket",
            "WebSocketSessionServerConfig": "easycat.transports.websocket",
            "WebSocketTransport": "easycat.transports.websocket",
            "WebSocketTransportConfig": "easycat.transports.websocket",
            "WebTransportConnectionTransport": "easycat.transports.webtransport",
            "WebTransportServer": "easycat.transports.webtransport",
            "WebTransportTransport": "easycat.transports.webtransport",
            "WebTransportTransportConfig": "easycat.transports.webtransport",
            "twilio_websocket_signature_process_request": "easycat.transports.twilio",
            "webrtc_ice_servers_from_env": "easycat.transports.webrtc_config",
            "webrtc_transport_config_from_env": "easycat.transports.webrtc_config",
            "websocket_session_server_config_from_env": "easycat.transports.websocket",
        },
    )
