"""The WebSocket server: one session for each client that connects."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from http import HTTPStatus
from typing import TYPE_CHECKING

import websockets
from websockets.asyncio.server import ServerConnection
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

from easycat._internal.auth import authorized_bind, from_websocket
from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.logging import WEBSOCKET_SERVER_LOGGER
from easycat.server._open_session import open_session
from easycat.server.health import OperationalEndpoints
from easycat.server.session_manager import SessionManager
from easycat.server.websocket_runtime import WebSocketSessionRuntime
from easycat.session import Session
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES
from easycat.transports.websocket import WebSocketConnectionTransport

if TYPE_CHECKING:
    from easycat.app import PerSession, VoiceApp
    from easycat.server.config import WebSocketServerConfig


def _plain_response(status: HTTPStatus, body: str) -> Response:
    payload = body.encode()
    return Response(
        status.value,
        status.phrase,
        Headers(
            [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Content-Length", str(len(payload))),
            ]
        ),
        payload,
    )


async def serve(
    app: VoiceApp,
    config: WebSocketServerConfig,
    *,
    per_session: PerSession | None = None,
    stop: asyncio.Event,
    show_transcript: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Give each client that connects its own session, until ``stop`` is set.

    ``on_ready`` is called once, when the server accepts callers. When it stops, it
    gives the bot ``config.drain_timeout_s`` to finish its sentence in each call.
    """
    auth = config.auth()

    async def build_session(ws: ServerConnection) -> Session:
        transport = WebSocketConnectionTransport(ws, config.transport_config())
        return await open_session(app, per_session, transport)

    runtime = WebSocketSessionRuntime[ServerConnection, Session](
        manager=SessionManager[int](),
        max_sessions=config.max_sessions,
        runtime_supervisor=RuntimeSupervisor(capacity=1),
        runtime_id="standalone-websocket-server",
        session_factory=build_session,
        show_transcript=show_transcript,
    )
    endpoints = OperationalEndpoints(runtime.gate, auth=auth)

    def process_request(_ws: ServerConnection, request: Request) -> Response | None:
        if (answer := endpoints.answer_handshake(request)) is not None:
            return answer
        if auth is not None:
            result = auth.authorize(from_websocket(request.headers, request.path))
            if not result.allowed:
                runtime.gate.reject(result.reason)
                return _plain_response(
                    HTTPStatus.UNAUTHORIZED, "Missing or invalid bearer token.\n"
                )
        return None

    server = await authorized_bind(
        config.host,
        auth=auth,
        unsafe_allow_no_auth=config.unsafe_allow_no_auth,
        binder=lambda bind_host: websockets.serve(
            runtime.handle,
            bind_host,
            config.port,
            process_request=process_request,
            compression=None,
            max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
            logger=WEBSOCKET_SERVER_LOGGER,
        ),
    )
    try:
        if on_ready is not None:
            on_ready()
        await stop.wait()
    finally:
        await runtime.drain(
            server,
            drain_timeout_s=config.drain_timeout_s,
            force_timeout_s=config.force_shutdown_timeout_s,
        )
