"""Server functions that take a ``config_factory``, on top of the ``VoiceApp`` servers.

``config_factory(transport)`` returns the ``EasyConfig`` or the session of one caller.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from easycat._internal.auth import EASYCAT_SERVE_TOKEN_ENV
from easycat._internal.signals import create_shutdown_event
from easycat._internal.teardown_budgets import (
    SERVER_DRAIN_TIMEOUT_S,
    SERVER_FORCE_SHUTDOWN_TIMEOUT_S,
    STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
)
from easycat.app import VoiceApp
from easycat.config.easy import create_session
from easycat.server.config import (
    BrowserServerConfig,
    WebSocketServerConfig,
    WebTransportServerConfig,
)
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport_config import WebTransportTransportConfig


@dataclass(frozen=True)
class WebSocketSessionServerConfig:
    """Settings for :func:`easycat.server.serve_websocket_sessions`."""

    host: str = "127.0.0.1"
    port: int = 8765
    auth_token: str | None = field(default=None, repr=False)
    max_sessions: int = 10
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S
    force_shutdown_timeout_s: float = SERVER_FORCE_SHUTDOWN_TIMEOUT_S


def websocket_session_server_config_from_env(
    prefix: str = "EASYCAT_WS",
) -> WebSocketSessionServerConfig:
    """Load WebSocket session-server settings from environment variables."""
    return WebSocketSessionServerConfig(
        host=os.getenv(f"{prefix}_HOST", "127.0.0.1"),
        port=int(os.getenv(f"{prefix}_PORT", "8765")),
        auth_token=os.getenv(EASYCAT_SERVE_TOKEN_ENV),
        max_sessions=int(os.getenv(f"{prefix}_MAX_SESSIONS", "10")),
        drain_timeout_s=float(os.getenv(f"{prefix}_DRAIN_TIMEOUT_S", str(SERVER_DRAIN_TIMEOUT_S))),
        force_shutdown_timeout_s=float(
            os.getenv(
                f"{prefix}_FORCE_SHUTDOWN_TIMEOUT_S",
                str(SERVER_FORCE_SHUTDOWN_TIMEOUT_S),
            )
        ),
    )


ConfigFactory = Callable[[Any], Any]

#: Every session comes from the factory, so the app behind it stays empty.
_APP = VoiceApp(agent=None)


async def serve_webrtc_config_sessions(
    config_factory: ConfigFactory,
    config: WebRTCTransportConfig | None = None,
    *,
    stop_event: asyncio.Event | None = None,
    runtime_feedback: bool = True,
    announce: bool = True,
    unsafe_allow_no_auth: bool = False,
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S,
    force_shutdown_timeout_s: float = STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
) -> None:
    """Serve one session per browser that connects over WebRTC."""
    from easycat.server import browser

    settings = config or WebRTCTransportConfig()
    await browser.serve(
        _APP,
        _GivenBrowserConfig(
            given=settings,
            host=settings.host,
            port=settings.port,
            serve_token=settings.auth_token,
            allow_query_token=settings.allow_query_token,
            unsafe_allow_no_auth=unsafe_allow_no_auth,
            max_sessions=settings.max_sessions,
            drain_timeout_s=drain_timeout_s,
            force_shutdown_timeout_s=force_shutdown_timeout_s,
        ),
        per_session=_per_session(config_factory),
        stop=stop_event or create_shutdown_event(),
        show_transcript=runtime_feedback,
        on_ready=_announcement(
            announce, f"Open http://{settings.host}:{settings.port} in your browser"
        ),
    )


def run_webrtc_config_server(
    config_factory: ConfigFactory, config: WebRTCTransportConfig | None = None, **settings: Any
) -> None:
    """Run :func:`serve_webrtc_config_sessions` until Ctrl+C."""
    asyncio.run(serve_webrtc_config_sessions(config_factory, config, **settings))


async def serve_websocket_config_sessions(
    config_factory: ConfigFactory,
    config: WebSocketSessionServerConfig | None = None,
    *,
    transport_config: WebSocketTransportConfig | None = None,
    stop_event: asyncio.Event | None = None,
    runtime_feedback: bool = True,
    announce: bool = True,
    unsafe_allow_no_auth: bool = False,
    allow_query_token: bool = False,
) -> None:
    """Serve one session per WebSocket client."""
    from easycat.server import websocket

    settings = config or WebSocketSessionServerConfig()
    await websocket.serve(
        _APP,
        WebSocketServerConfig(
            host=settings.host,
            port=settings.port,
            serve_token=settings.auth_token,
            allow_query_token=allow_query_token,
            unsafe_allow_no_auth=unsafe_allow_no_auth,
            max_sessions=settings.max_sessions,
            audio_format=(transport_config or WebSocketTransportConfig()).audio_format,
            drain_timeout_s=settings.drain_timeout_s,
            force_shutdown_timeout_s=settings.force_shutdown_timeout_s,
        ),
        per_session=_per_session(config_factory),
        stop=stop_event or create_shutdown_event(),
        show_transcript=runtime_feedback,
        on_ready=_announcement(
            announce, f"Connect WebSocket clients to ws://{settings.host}:{settings.port}"
        ),
    )


def run_websocket_config_server(
    config_factory: ConfigFactory,
    config: WebSocketSessionServerConfig | None = None,
    **settings: Any,
) -> None:
    """Run :func:`serve_websocket_config_sessions` until Ctrl+C, with ``EASYCAT_WS_*`` defaults."""
    config = config or websocket_session_server_config_from_env()
    asyncio.run(serve_websocket_config_sessions(config_factory, config, **settings))


async def serve_webtransport_config_sessions(
    config_factory: ConfigFactory,
    config: WebTransportTransportConfig,
    *,
    stop_event: asyncio.Event | None = None,
    runtime_feedback: bool = True,
    announce: bool = True,
) -> None:
    """Serve one session per WebTransport client."""
    from easycat.server import webtransport

    address = f"https://{config.host}:{config.port}{config.path}"
    await webtransport.serve(
        _APP,
        _GivenWebTransportConfig(given=config),
        per_session=_per_session(config_factory),
        stop=stop_event or create_shutdown_event(),
        show_transcript=runtime_feedback,
        on_ready=_announcement(announce, f"Connect WebTransport clients to {address}"),
    )


def run_webtransport_config_server(
    config_factory: ConfigFactory, config: WebTransportTransportConfig, **settings: Any
) -> None:
    """Run :func:`serve_webtransport_config_sessions` until Ctrl+C."""
    asyncio.run(serve_webtransport_config_sessions(config_factory, config, **settings))


@dataclass(frozen=True, kw_only=True)
class _GivenBrowserConfig(BrowserServerConfig):
    given: WebRTCTransportConfig

    def signaling_config(self) -> WebRTCTransportConfig:
        return self.given


@dataclass(frozen=True, kw_only=True)
class _GivenWebTransportConfig(WebTransportServerConfig):
    given: WebTransportTransportConfig

    def listener_config(self) -> WebTransportTransportConfig:
        return self.given


def _per_session(config_factory: ConfigFactory) -> Callable[[VoiceApp, Any], Any]:
    def build(_app: VoiceApp, transport: Any) -> Any:
        made = config_factory(transport)
        if hasattr(made, "start") and hasattr(made, "stop"):
            return made
        return create_session(made)

    return build


def _announcement(announce: bool, how_to_connect: str) -> Callable[[], None] | None:
    if not announce:
        return None
    return lambda: print(f"\nServer ready. {how_to_connect}\nPress Ctrl+C to stop.\n")
