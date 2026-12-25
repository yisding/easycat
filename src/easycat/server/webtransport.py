"""The WebTransport server: one session for each client that connects over HTTP/3."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from easycat._launch.terminal import print_transcript
from easycat.server._open_session import PerSession, open_session
from easycat.server.session_manager import SessionManager, log_session_stop_failures
from easycat.transports.webtransport import (
    WebTransportConnectionTransport,
    WebTransportServer,
)

if TYPE_CHECKING:
    from easycat.app import VoiceApp
    from easycat.server.config import WebTransportServerConfig

logger = logging.getLogger(__name__)


async def _shutdown_webtransport_sessions(
    server: WebTransportServer,
    manager: SessionManager[int],
) -> None:
    """Stop both owners, preserving the first failure while surfacing both."""
    primary_error: BaseException | None = None
    try:
        await server.stop()
    except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        primary_error = exc

    try:
        report = await manager.stop_all()
    except BaseException as exc:
        if primary_error is None:
            primary_error = exc
        else:
            logger.error("WebTransport session shutdown also raised", exc_info=exc)
    else:
        if (
            log_session_stop_failures(
                report,
                context="WebTransport session shutdown",
                log=logger,
            )
            and primary_error is None
        ):
            primary_error = RuntimeError(
                f"WebTransport shutdown retained {len(report.failures)} session(s)"
            )

    if primary_error is not None:
        raise primary_error


async def serve(
    app: VoiceApp,
    config: WebTransportServerConfig,
    *,
    per_session: PerSession | None = None,
    stop: asyncio.Event,
    show_transcript: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Give each client that connects its own session, until ``stop`` is set.

    ``on_ready`` is called once, when the server accepts callers. A stopping server
    ends the calls that are under way.
    """
    manager: SessionManager[int] = SessionManager()

    async def handle_connection(transport: WebTransportConnectionTransport) -> None:
        session = await open_session(app, per_session, transport)
        if show_transcript:
            print_transcript(session)
        async with manager.connection(id(transport), session):
            await transport.wait_closed()

    server = WebTransportServer(config.listener_config(), handle_connection)
    await server.start()
    try:
        if on_ready is not None:
            on_ready()
        await stop.wait()
    finally:
        await _shutdown_webtransport_sessions(server, manager)
