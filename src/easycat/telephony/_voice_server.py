"""What the Twilio and Telnyx servers share.

A phone server has two listeners. The carrier posts a webhook to the first one when
somebody calls. The answer tells the carrier to open a WebSocket to the second one,
which carries the audio of the call. The carrier modules own webhook verification,
stream tokens and the transport; this module owns both listeners and the sessions.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Self

import websockets

from easycat._internal.auth import BearerTokenAuth
from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.env import is_truthy
from easycat._internal.extras import is_installed
from easycat._internal.logging import WEBSOCKET_SERVER_LOGGER
from easycat._internal.net import is_loopback_host
from easycat._internal.numeric import is_finite_number
from easycat._internal.teardown_budgets import SERVER_DRAIN_TIMEOUT_S
from easycat.errors import EASYCAT_E202, EasyConfigError
from easycat.server._open_session import open_session
from easycat.server.config import ServerConfig, where_problem
from easycat.server.health import OperationalEndpoints
from easycat.server.session_manager import SessionManager
from easycat.server.websocket_runtime import WebSocketSessionRuntime
from easycat.session._resolve import Problem
from easycat.telephony.call_sessions import CallSessionIndex
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES

if TYPE_CHECKING:
    from websockets.asyncio.server import ServerConnection

    from easycat.app import PerSession, VoiceApp
    from easycat.session import Session
    from easycat.transports._telephony_lifecycle import TelephonyConnectionTransportBase

logger = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class PhoneServerConfig(ServerConfig):
    """What a phone server needs to know, whichever carrier it answers.

    ``serve_token`` protects ``GET /metrics`` only. A carrier signs its requests instead.
    """

    #: Carriers call from the internet, so both listeners are public.
    host: str = "0.0.0.0"
    #: Where the carrier's webhook and the health endpoints answer.
    port: int = 8000
    #: Where the audio of the calls arrives.
    media_port: int = 8766
    #: The public ``wss://`` address of ``media_port``. The carrier opens it for each call.
    stream_url: str | None = None
    #: Answer webhooks that nobody signed. Anybody could then start calls at your expense.
    unsafe_allow_unsigned_webhooks: bool = False
    #: How long a media connection may wait before it says which call it belongs to.
    start_timeout_s: float = 10.0
    #: How long a stopping server waits for the bot to finish its sentence in each call.
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S

    carrier: ClassVar[str]
    #: The extra to install, and the modules that tell whether it is there.
    _extra: ClassVar[str]
    _modules: ClassVar[tuple[str, ...]]
    #: The environment variable that each setting falls back to.
    _variables: ClassVar[Mapping[str, str]]

    def __post_init__(self) -> None:
        super().__post_init__()
        self._require_whole_number("media_port", 0, 65535)
        if self.media_port == self.port != 0:
            raise self._invalid("media_port", f"another port than port={self.port}")
        if not is_finite_number(self.start_timeout_s) or self.start_timeout_s <= 0:
            raise self._invalid("start_timeout_s", "a positive number of seconds")

    @classmethod
    def from_env(cls, **options: Any) -> Self:
        """Take the settings that ``options`` leave out from the carrier's variables.

        An option that is ``None`` or empty counts as left out.
        """
        settings = {name: value for name, value in options.items() if value not in (None, "")}
        for name, variable in cls._variables.items():
            value = os.environ.get(variable, "").strip()
            if value and name not in settings:
                settings[name] = _read_setting(variable, value, like=getattr(cls, name))
        return cls(**settings)

    def problems(self) -> Iterator[Problem]:
        """Report what would stop this server from starting."""
        for module in self._modules:
            if not is_installed(module):
                yield Problem("missing-extra", "where", EASYCAT_E202(extra=self._extra))
        variable = self._variables["stream_url"]
        if not self.stream_url:
            yield where_problem(
                "settings",
                f"{self.carrier} needs the public wss:// address of port {self.media_port}, "
                f"where it sends the audio of a call. Set {variable}, or pass stream_url=.",
            )
        elif not self.stream_url.lower().startswith(("wss://", "ws://")):
            yield where_problem(
                "settings",
                f"stream_url has to start with wss:// (got {self.stream_url!r}). It is the "
                f"public address of port {self.media_port}.",
            )

    def _needs(self, setting: str, purpose: str, *, instead: str = "") -> Problem:
        return where_problem(
            "missing-key",
            f"The {self.carrier} server needs {setting} to {purpose}. "
            f"Set {self._variables[setting]}, or pass {setting}=.{instead}",
        )

    def _needs_signature_check(self, setting: str) -> Problem:
        return self._needs(
            setting,
            f"check that a request is from {self.carrier}",
            instead=" For a test on your own machine, unsafe_allow_unsigned_webhooks=True does "
            "without the check.",
        )

    def _ready_message(self, webhook_path: str) -> str:
        return (
            f"{self.carrier} webhook: http://{self.host}:{self.port}{webhook_path}\n"
            f"Call audio: ws://{self.host}:{self.media_port}, "
            f"which {self.carrier} reaches at {self.stream_url}\n"
            "Set the public address of the webhook in the settings of your phone number."
        )

    def metrics_auth(self) -> BearerTokenAuth | None:
        """Return who may read ``GET /metrics`` next to the carrier's webhook.

        The webhook listener has to be public and the carrier signs its requests, so
        it needs no bearer token to start. The call counts are not public: without a
        token they are readable on a loopback bind only (a blank token denies every
        request).
        """
        auth = self.auth()
        if auth is None and not is_loopback_host(self.host):
            return BearerTokenAuth(token="")
        return auth


def _read_setting(variable: str, value: str, *, like: Any) -> Any:
    """Turn the text of an environment variable into the type of ``like``."""
    if isinstance(like, bool):
        return is_truthy(value)
    if not isinstance(like, float):
        return value
    try:
        return float(value)
    except ValueError:
        raise EasyConfigError(f"{variable} must be a number of seconds (got {value!r}).") from None


async def serve_calls(
    app: VoiceApp,
    config: PhoneServerConfig,
    *,
    web: Any,
    webhook_path: str,
    handle_webhook: Callable[[Any, Callable[[], bool]], Awaitable[Any]],
    build_transport: Callable[[ServerConnection], TelephonyConnectionTransportBase],
    calls: CallSessionIndex,
    process_request: Callable[..., Any] | None = None,
    per_session: PerSession | None,
    stop: asyncio.Event,
    show_transcript: bool,
    on_ready: Callable[[], None] | None,
) -> None:
    """Give each caller their own session until ``stop`` is set, then drain the calls.

    ``handle_webhook`` gets the request, and a function that tells whether to turn a new
    call down because the server is full or stopping. ``build_transport`` wraps each
    accepted media socket. A session is only built once that transport has authenticated
    its ``start`` frame.
    """
    carrier = config.carrier

    async def build_session(ws: ServerConnection) -> Session | None:
        transport = build_transport(ws)
        if not await transport.wait_for_start(timeout_s=config.start_timeout_s):
            return None
        try:
            return await open_session(app, per_session, transport)
        except BaseException:
            # Twilio ends a call when its connection closes. Telnyx does not.
            telnyx_call = getattr(transport, "call_control_id", None)
            await transport.disconnect()
            if telnyx_call:
                await calls.end(telnyx_call)
            raise

    runtime: WebSocketSessionRuntime[ServerConnection, Session] = WebSocketSessionRuntime(
        manager=SessionManager[int](),
        max_sessions=config.max_sessions,
        runtime_supervisor=RuntimeSupervisor(capacity=1),
        runtime_id=f"{carrier.lower()}-media-server",
        session_factory=build_session,
        show_transcript=show_transcript,
        on_session=calls.track,
    )

    def line_is_busy() -> bool:
        gate = runtime.gate
        if not gate.is_draining and max(gate.reserved_count, len(calls)) < gate.max_sessions:
            return False
        gate.reject()
        return True

    media_server = await websockets.serve(
        runtime.handle,
        config.host,
        config.media_port,
        process_request=process_request,
        compression=None,
        max_size=MAX_WEBSOCKET_MESSAGE_BYTES,
        logger=WEBSOCKET_SERVER_LOGGER,
    )
    # The helper closes the already-bound media listener if its own setup fails
    # (e.g. port in use) so the port is not leaked before the steady-state
    # try/finally below takes over teardown.
    runner, site = await start_webhook_listener(
        carrier=carrier,
        config=config,
        web=web,
        webhook_path=webhook_path,
        handle_webhook=lambda request: handle_webhook(request, line_is_busy),
        media_server=media_server,
        endpoints=OperationalEndpoints(runtime.gate, auth=config.metrics_auth()),
    )
    try:
        if on_ready is not None:
            on_ready()
        await stop.wait()
    finally:
        await shutdown_voice_app(
            carrier=carrier,
            config=config,
            runtime=runtime,
            media_server=media_server,
            site=site,
            runner=runner,
            calls=calls,
        )


async def start_webhook_listener(
    *,
    carrier: str,
    config: PhoneServerConfig,
    web: Any,
    webhook_path: str,
    handle_webhook: Callable[[Any], Awaitable[Any]],
    media_server: Any,
    endpoints: OperationalEndpoints,
) -> tuple[Any, Any]:
    """Start the aiohttp listener for the webhook and the operational endpoints.

    Returns ``(runner, site)``.

    The media WebSocket listener is already bound by the time this runs. If HTTP
    listener setup fails (for example because ``port`` is already in use),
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
        site = web.TCPSite(runner, config.host, config.port)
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
    config: PhoneServerConfig,
    runtime: Any,
    media_server: Any,
    site: Any,
    runner: Any,
    calls: CallSessionIndex,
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
            await guarded("hang-up of the waiting calls", calls.close())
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
