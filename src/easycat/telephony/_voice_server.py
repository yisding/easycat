"""The two-listener server behind the Twilio and Telnyx voice apps.

A telephony voice app runs an :mod:`aiohttp.web` listener for the carrier's
webhook and a raw :func:`websockets.serve` listener for the media streams the
webhook hands out. Carrier modules own webhook verification, stream tokens and
the transport; this module owns both listeners and the session runtime.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

import websockets

from easycat._internal.auth import BearerTokenAuth, bearer_auth_from_env
from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.net import is_loopback_host
from easycat._internal.numeric import is_finite_number
from easycat._internal.signals import create_shutdown_event
from easycat.server.health import OperationalEndpoints
from easycat.server.websocket_runtime import WebSocketSessionRuntime
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection

    from easycat.config import EasyConfig
    from easycat.session import Session
    from easycat.transports._telephony_lifecycle import TelephonyConnectionTransportBase

logger = logging.getLogger(__name__)


class VoiceServerConfig(Protocol):
    """Listener and lifecycle settings every carrier's server config provides."""

    @property
    def host(self) -> str: ...
    @property
    def media_port(self) -> int: ...
    @property
    def http_host(self) -> str: ...
    @property
    def http_port(self) -> int: ...
    @property
    def max_sessions(self) -> int: ...
    @property
    def start_timeout_s(self) -> float: ...
    @property
    def drain_timeout_s(self) -> float: ...
    @property
    def force_shutdown_timeout_s(self) -> float: ...


def validate_server_timeouts(config: VoiceServerConfig) -> None:
    """Reject invalid timeouts before any listener is bound.

    The shutdown budgets use the rule ``runtime.drain`` applies (finite and
    ``>= 0``; ``0`` drains by force at once). Checking them only at shutdown
    would let the server take calls with a config that ``drain`` then rejects
    before stopping any live session (gh 1259).
    """
    config_name = type(config).__name__
    if not is_finite_number(config.start_timeout_s) or config.start_timeout_s <= 0:
        raise ValueError(f"{config_name}.start_timeout_s must be positive")
    for name, value in (
        ("drain_timeout_s", config.drain_timeout_s),
        ("force_shutdown_timeout_s", config.force_shutdown_timeout_s),
    ):
        if not is_finite_number(value) or value < 0:
            raise ValueError(f"{config_name}.{name} must be a finite number >= 0")


async def serve_voice_app(
    *,
    carrier: str,
    config: VoiceServerConfig,
    web: Any,
    webhook_path: str,
    handle_webhook: Callable[[Any], Awaitable[Any]],
    build_transport: Callable[[ServerConnection], TelephonyConnectionTransportBase],
    config_factory: Callable[[Any], EasyConfig],
    process_request: Callable[..., Any] | None = None,
) -> None:
    """Serve calls until shutdown is signalled, then drain them.

    ``build_transport`` wraps each accepted media socket. A session is only
    built once that transport has authenticated its ``start`` frame.
    """
    from easycat.config import create_session
    from easycat.server.session_manager import SessionManager

    async def build_session(ws: ServerConnection) -> Session | None:
        transport = build_transport(ws)
        if not await transport.wait_for_start(timeout_s=config.start_timeout_s):
            return None
        try:
            return create_session(config_factory(transport))
        except BaseException:
            await transport.disconnect()
            raise

    manager: SessionManager[int] = SessionManager()
    runtime: WebSocketSessionRuntime[ServerConnection, Session] = WebSocketSessionRuntime(
        manager=manager,
        max_sessions=config.max_sessions,
        runtime_supervisor=RuntimeSupervisor(capacity=1),
        runtime_id=f"{carrier.lower()}-media-server",
        session_factory=build_session,
        runtime_feedback=True,
    )
    media_server = await websockets.serve(
        runtime.handle,
        config.host,
        config.media_port,
        process_request=process_request,
        compression=None,
        max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
    )
    # The helper closes the already-bound media listener if its own setup fails
    # (e.g. http_port in use) so the port is not leaked before the steady-state
    # try/finally below takes over teardown.
    runner, site = await start_webhook_listener(
        carrier=carrier,
        config=config,
        web=web,
        webhook_path=webhook_path,
        handle_webhook=handle_webhook,
        media_server=media_server,
        endpoints=OperationalEndpoints(runtime.gate, auth=_metrics_auth(config.http_host)),
    )
    print(
        f"\nServer ready. {carrier} webhook: "
        f"http://{config.http_host}:{config.http_port}{webhook_path}, "
        f"call audio: ws://{config.host}:{config.media_port}"
    )
    print("Press Ctrl+C to stop.\n")

    event = create_shutdown_event()
    try:
        await event.wait()
    finally:
        await shutdown_voice_app(
            carrier=carrier,
            config=config,
            runtime=runtime,
            media_server=media_server,
            site=site,
            runner=runner,
        )


def _metrics_auth(http_host: str) -> BearerTokenAuth | None:
    """Return who may read ``GET /metrics`` next to the carrier's webhook.

    The webhook listener has to be public and the carrier signs its requests, so
    it needs no bearer token to start. The call counts are not public: without
    ``EASYCAT_SERVE_TOKEN`` they are readable on a loopback bind only (a blank
    token denies every request).
    """
    auth = bearer_auth_from_env()
    if auth is None and not is_loopback_host(http_host):
        return BearerTokenAuth(token="")
    return auth


async def start_webhook_listener(
    *,
    carrier: str,
    config: VoiceServerConfig,
    web: Any,
    webhook_path: str,
    handle_webhook: Callable[[Any], Awaitable[Any]],
    media_server: Any,
    endpoints: OperationalEndpoints,
) -> tuple[Any, Any]:
    """Start the aiohttp listener for the webhook and the operational endpoints.

    Returns ``(runner, site)``.

    The media WebSocket listener is already bound by the time this runs. If HTTP
    listener setup fails (for example because ``http_port`` is already in use),
    close the media listener and tear down the partially set-up runner before
    re-raising, so a startup failure does not leak the bound media port.
    """
    app = web.Application()
    app.router.add_post(webhook_path, handle_webhook)
    endpoints.add_to(app, web=web)
    runner = web.AppRunner(app)
    started = False
    try:
        await runner.setup()
        site = web.TCPSite(runner, config.http_host, config.http_port)
        await site.start()
        started = True
    finally:
        if not started:
            # HTTP setup can fail after the raw media listener was bound. Run
            # every independent rollback stage even if one listener operation
            # fails, while preserving the original startup exception (or task
            # cancellation) as the outcome.
            try:
                media_server.close()
            except Exception:
                logger.warning(
                    "%s media listener close failed during HTTP startup rollback",
                    carrier,
                    exc_info=True,
                )
            try:
                await runner.cleanup()
            except Exception:
                logger.warning(
                    "%s HTTP runner cleanup failed during startup rollback",
                    carrier,
                    exc_info=True,
                )
            finally:
                # Cancellation while runner cleanup is suspended must not skip
                # ownership of the already-closed raw media listener.
                try:
                    await media_server.wait_closed()
                except Exception:
                    logger.warning(
                        "%s media listener wait failed during HTTP startup rollback",
                        carrier,
                        exc_info=True,
                    )
    return runner, site


async def shutdown_voice_app(
    *,
    carrier: str,
    config: VoiceServerConfig,
    runtime: Any,
    media_server: Any,
    site: Any,
    runner: Any,
) -> None:
    """Drain media sessions even when the webhook listener cleanup fails."""
    listener_error: Exception | None = None

    def record_listener_error(stage: str, exc: Exception) -> None:
        nonlocal listener_error
        if listener_error is None:
            listener_error = exc
        else:
            logger.warning("%s %s also failed", carrier, stage)

    async def guarded(stage: str, cleanup: Awaitable[Any]) -> None:
        try:
            await cleanup
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            record_listener_error(stage, exc)

    # Nest the stages so a cancellation during either listener await still runs
    # the session drain. ``CancelledError`` deliberately is not caught: once
    # cleanup has been given its chance, it propagates to the caller, ahead of
    # any listener error, with ordinary cancellation semantics.
    try:
        # Set the drain fence before stopping the HTTP listener so accepted
        # media connections cannot turn into new sessions during shutdown. A
        # listener implementation can still reject ``close()``; that must not
        # skip the independent HTTP cleanup or the runtime's session drain.
        try:
            runtime.start_draining(media_server)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            record_listener_error("media listener close", exc)
        await guarded("HTTP site stop", site.stop())
    finally:
        try:
            await guarded("HTTP runner cleanup", runner.cleanup())
        finally:
            await guarded(
                "media runtime drain",
                runtime.drain(
                    media_server,
                    drain_timeout_s=config.drain_timeout_s,
                    force_timeout_s=config.force_shutdown_timeout_s,
                ),
            )
    if listener_error is not None:
        raise listener_error
