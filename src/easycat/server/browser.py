"""The browser server: a web page, and one session for each browser that connects.

:class:`WebRTCRoutes` holds the signaling routes and the sessions they start.
:func:`serve` runs them on their own HTTP listener, next to the operational
endpoints, and drains the sessions at shutdown. The config, stats,
health, root and CORS handlers are shared with the single-peer
:class:`~easycat.transports.webrtc.WebRTCTransport` through
:class:`~easycat.transports.webrtc_signaling.WebRTCSignalingHandlers`.

aiohttp and aiortc are imported only when a server starts, so
``import easycat.server`` stays light.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING, Any

from easycat._internal.auth import authorized_bind, enforce_bind_guard
from easycat._internal.event_tasks import RuntimeTaskScope, wait_for_owned_future
from easycat._internal.extras import require_module
from easycat._launch.terminal import print_transcript
from easycat.server._open_session import open_session
from easycat.server.capacity import SESSION_LIMIT_MESSAGE, CapacityGate
from easycat.server.health import OperationalEndpoints
from easycat.server.session_manager import (
    SessionManager,
    SessionStopReport,
    log_session_stop_failures,
)
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.webrtc_signaling import WebRTCSignalingHandlers

if TYPE_CHECKING:
    from easycat._internal.auth import AuthPolicy
    from easycat.app import PerSession, VoiceApp
    from easycat.server.config import BrowserServerConfig
    from easycat.session import Session
    from easycat.transports.webrtc import WebRTCTransport

logger = logging.getLogger(__name__)

_OFFER_CLEANUP_TASK = "webrtc_offer_cleanup"
_OFFER_CLEANUP_COHORT = "webrtc-offer-cleanup"
_FORCE_CLEANUP_TASK = "webrtc_force_cleanup"
_FORCE_CLEANUP_COHORT = "webrtc-force-cleanup"
_STANDALONE_SWEEP_TASK = "standalone_webrtc_session_sweep"
_STANDALONE_SWEEP_COHORT = "standalone-webrtc-session-sweep"
_STANDALONE_SWEEP_SCOPES: set[RuntimeTaskScope] = set()


def _standalone_sweep_error(
    *,
    swept: bool,
    sweep_task: asyncio.Task[SessionStopReport[int]],
    timeout_s: float,
) -> RuntimeError | None:
    """Surface a completed sweep report without losing hard-timeout behavior."""
    if not swept:
        logger.warning(
            "Standalone WebRTC session cleanup exceeded %.2fs; abandoning final sweep",
            timeout_s,
        )
        return None
    report = sweep_task.result()
    if not isinstance(report, SessionStopReport) or not log_session_stop_failures(
        report,
        context="Standalone WebRTC session shutdown",
        log=logger,
    ):
        return None
    return RuntimeError(f"Standalone WebRTC shutdown retained {len(report.failures)} session(s)")


def _discard_settled_standalone_sweep_scope(
    scope: RuntimeTaskScope,
    _task: asyncio.Task[Any],
) -> None:
    """Release the module anchor only after its sweep task has settled."""
    _STANDALONE_SWEEP_SCOPES.discard(scope)


def _retain_standalone_sweep_scope(
    scope: RuntimeTaskScope,
    task: asyncio.Task[Any],
) -> None:
    """Anchor a standalone sweep scope until its owned task settles."""
    _STANDALONE_SWEEP_SCOPES.add(scope)
    task.add_done_callback(partial(_discard_settled_standalone_sweep_scope, scope))


class WebRTCRoutes:
    """The WebRTC signaling routes and the sessions they start.

    Only :meth:`handle_offer` builds a :class:`WebRTCTransport`, one per accepted
    offer; every other handler works from the config and this object's per-server
    state. The injected :class:`CapacityGate` owns capacity and draining. Each
    started session is also put into ``active_session_objs``, keyed by its gate
    key, so that the shutdown sequence can stop it.
    """

    def __init__(
        self,
        config: WebRTCTransportConfig,
        *,
        auth: AuthPolicy | None,
        open_session: Callable[[WebRTCTransport], Session | Awaitable[Session]],
        gate: CapacityGate[int],
        manager: SessionManager[int],
        show_transcript: bool = False,
        active_session_objs: dict[int, Any] | None = None,
    ) -> None:
        self._config = config
        self._auth = auth
        self._open_session = open_session
        self._gate = gate
        self._manager = manager
        self._show_transcript = show_transcript
        self._active_session_objs = active_session_objs
        # Set by register().
        self._web: Any = None
        self._signaling: WebRTCSignalingHandlers
        # Owns per-offer transport cleanup tasks so ``stop`` can cancel them.
        self._cleanup_task_scope = RuntimeTaskScope(
            owner_label="webrtc-routes",
            member_name=_OFFER_CLEANUP_TASK,
            cohort=_OFFER_CLEANUP_COHORT,
            logger=logger,
            failure_message="WebRTC offer cleanup task failed",
            drop_if_closed=False,
            release_standalone_when_idle=True,
        )
        self._force_cleanup_task_scope = RuntimeTaskScope(
            owner_label="webrtc-routes-force-cleanup",
            member_name=_FORCE_CLEANUP_TASK,
            cohort=_FORCE_CLEANUP_COHORT,
            logger=logger,
            failure_message="WebRTC forced cleanup task failed",
            drop_if_closed=False,
            release_standalone_when_idle=True,
        )
        self._cleanup_task_keys: dict[asyncio.Task[Any], int] = {}
        self._released_cleanup_keys: set[int] = set()

    # ── Registration ─────────────────────────────────────────────────

    def register(self, app: Any, *, web: Any) -> None:
        """Add the signaling routes, the root and the static client to ``app``."""
        self._web = web
        self._signaling = WebRTCSignalingHandlers(
            self._config, web=web, auth=self._auth, health_payload=self._health_payload
        )
        self._signaling.register(app, offer=self.handle_offer)

    def _health_payload(self) -> dict[str, Any]:
        return {
            "status": "draining" if self._gate.is_draining else "ok",
            "active_sessions": self._gate.active_count,
            "max_sessions": self._config.max_sessions,
        }

    # ── Offer (genuinely per-peer) ───────────────────────────────────

    async def handle_offer(self, request: Any) -> Any:
        """Reserve capacity, negotiate a real per-offer peer, build a session.

        Rejects with 401 without a valid token and with 503 while draining or at
        capacity. Each accepted offer gets an ISOLATED :class:`WebRTCTransport`
        (the genuine peer connection); the session is tracked on the gate, the
        manager and the active-session map so the drain step can force-stop it.
        """
        from easycat.transports.webrtc import WebRTCTransport

        auth_reason = self._signaling.auth_reason(request)
        if auth_reason != "allowed":
            self._gate.reject(auth_reason)
            return self._signaling.unauthorized_response(request)
        if not self._gate.try_acquire():
            if self._gate.is_draining:
                return self._shutting_down(request)
            return self._signaling.json_response(
                request, {"error": SESSION_LIMIT_MESSAGE}, status=503
            )

        # The per-offer transport authorizes nothing itself (auth already ran at
        # this unified layer): drop the token + the static dir from its config.
        transport = WebRTCTransport(replace(self._config, static_dir=None, auth_token=None))
        transport._prepare_external_signaling(self._web)
        key = id(transport)
        session_started = False
        try:
            response = await transport._handle_offer(request)
            if getattr(response, "status", 200) >= 400:
                await transport.disconnect()
                self._gate.release()
                return response

            transport._offer_request = request
            # Negotiation may suspend for long enough that shutdown starts after
            # the admission check above. Do not start a session that was absent
            # from the drain snapshot; _register_session has a second fence
            # around the asynchronous Session.start() window.
            if self._gate.is_draining or not await self._register_session(key, transport):
                return await self._reject_draining_offer(request, transport)
            session_started = True
            return response
        except BaseException:
            # Request-handler cancellation is a normal aiohttp shutdown/client
            # disconnect path, but ``CancelledError`` does not inherit from
            # ``Exception``. Always unwind the peer and its reservation before
            # propagating cancellation (or another base exception), otherwise
            # one abandoned offer can permanently consume server capacity.
            if session_started:
                try:
                    await self._unregister_session(key)
                except BaseException:
                    # Cleanup is best-effort and must never replace the original
                    # offer failure/cancellation that aiohttp is waiting for.
                    logger.warning(
                        "Failed to unregister WebRTC session after offer failure",
                        exc_info=True,
                    )
            try:
                await transport.disconnect()
            except BaseException:
                logger.warning(
                    "Failed to disconnect WebRTC transport after offer failure",
                    exc_info=True,
                )
            self._gate.release()
            raise

    async def _register_session(self, key: int, transport: WebRTCTransport) -> bool:
        """Build + start + track the session for an accepted per-offer transport.

        Awaits ``manager.add``, which starts the session, so ``/offer`` only
        succeeds when the bot can talk. Returns ``False`` when draining starts while
        ``manager.add`` is suspended; the caller then tears down the negotiated
        peer and returns a 503 response.
        """
        opened = self._open_session(transport)
        session = await opened if inspect.isawaitable(opened) else opened
        if self._show_transcript:
            print_transcript(session)
        await self._manager.add(key, session)
        # There is no await between this fence and ``gate.track`` below. If a
        # drain began during Session.start(), remove the just-started session
        # before it can miss the drain's active-session snapshot.
        if self._gate.is_draining:
            # This session was never published to the gate, so the bounded
            # drain cannot see or escalate it. Force removal here rather than
            # letting an unbounded graceful stop hold the offer handler (and
            # aiohttp runner cleanup) past the server shutdown deadline.
            await self._manager.remove(key, force=True)
            return False
        # ``manager.add`` already STARTED the session. ``handle_offer``'s except
        # only runs its unregister when ``session_started`` is True, and that flag
        # is set by the caller AFTER this method returns — so any failure wiring up
        # the remaining bookkeeping below (forwarder / cleanup task) would otherwise
        # leave the started session registered forever (never stopped) with its gate
        # slot orphaned. Unwind it here so a partial registration cannot leak.
        try:
            self._gate.track(key)
            if self._active_session_objs is not None:
                self._active_session_objs[key] = session
            transport._ensure_browser_event_forwarder()
            self._released_cleanup_keys.discard(key)
            self._start_cleanup_task(key, transport)
            return True
        except Exception:
            # Stop + drop the started session (``manager.remove`` stops it) and
            # clear any partial gate/active-map bookkeeping. The gate reservation
            # itself is released by ``handle_offer``'s except (no cleanup task ran).
            await self._unregister_session(key)
            raise

    def _shutting_down(self, request: Any) -> Any:
        return self._signaling.json_response(
            request, {"error": "Server is shutting down"}, status=503
        )

    async def _reject_draining_offer(self, request: Any, transport: WebRTCTransport) -> Any:
        """Release a negotiated peer that crossed the server drain boundary."""
        self._gate.reject()
        await transport.disconnect()
        self._gate.release()
        return self._shutting_down(request)

    async def _unregister_session(self, key: int) -> None:
        """Untrack a session that failed after being registered."""
        await self._manager.finish(key)
        self._gate.untrack(key)
        if self._active_session_objs is not None:
            self._active_session_objs.pop(key, None)

    async def _cleanup_session(self, key: int, transport: WebRTCTransport) -> None:
        """Untrack + release once the peer connection closes."""
        try:
            await transport.wait_closed()
        finally:
            await self._finalize_session_cleanup(key, force=False)

    def _start_cleanup_task(
        self,
        key: int,
        transport: WebRTCTransport,
    ) -> asyncio.Task[Any]:
        """Start and index one scope-owned per-offer cleanup worker."""
        task = self._cleanup_task_scope.create_task(
            self._cleanup_session(key, transport),
            task_name="easycat-webrtc-offer-cleanup",
        )
        assert task is not None
        self._cleanup_task_keys[task] = key
        task.add_done_callback(self._cleanup_task_done)
        return task

    async def _finalize_session_cleanup(self, key: int, *, force: bool) -> None:
        """Stop and release one offer exactly once, including pre-start cancellation."""
        try:
            if force:
                await self._manager.remove(key, force=True)
            else:
                await self._manager.finish(key)
        finally:
            self._gate.untrack(key)
            if self._active_session_objs is not None:
                self._active_session_objs.pop(key, None)
            if key not in self._released_cleanup_keys:
                self._released_cleanup_keys.add(key)
                self._gate.release()

    def _cleanup_task_done(self, task: asyncio.Task[Any]) -> None:
        self._cleanup_task_keys.pop(task, None)

    async def cancel_cleanup_tasks(self, *, timeout_s: float | None = None) -> None:
        """Cancel + await the per-offer cleanup tasks (called on server stop)."""
        pending = [
            (task, self._cleanup_task_keys.get(task)) for task in self._cleanup_task_scope.tasks()
        ]
        for task, _key in pending:
            task.cancel()
        if pending:
            finalizers: list[asyncio.Task[Any]] = []
            for _task, key in pending:
                if key is None:
                    continue
                finalizer = self._force_cleanup_task_scope.create_task(
                    self._finalize_session_cleanup(key, force=True),
                    task_name=f"easycat-webrtc-force-cleanup-{key}",
                )
                assert finalizer is not None
                finalizers.append(finalizer)
            cleanup_tasks = [*(task for task, _key in pending), *finalizers]
            cleanup = asyncio.gather(
                *cleanup_tasks,
                return_exceptions=True,
            )
            results: list[Any | BaseException] | None
            if timeout_s is None:
                results = await cleanup
            else:
                completed = await wait_for_owned_future(cleanup, timeout_s=timeout_s)
                results = cleanup.result() if completed else None
            if results is not None:
                self._report_cleanup_results(
                    cleanup_tasks,
                    results,
                    explicitly_cancelled={task for task, _key in pending},
                )
            else:
                for finalizer in finalizers:
                    finalizer.add_done_callback(self._report_late_cleanup_result)
        await self._cleanup_task_scope.release_standalone_if_empty()
        await self._force_cleanup_task_scope.release_standalone_if_empty()

    def _report_cleanup_results(
        self,
        tasks: list[asyncio.Task[Any]],
        results: list[Any],
        *,
        explicitly_cancelled: set[asyncio.Task[Any]],
    ) -> None:
        """Log unexpected cleanup failures with the owning task's identity."""
        for task, result in zip(tasks, results, strict=True):
            if not isinstance(result, BaseException):
                continue
            if isinstance(result, asyncio.CancelledError) and task in explicitly_cancelled:
                continue
            logger.error(
                "WebRTC cleanup task %s failed",
                task.get_name(),
                exc_info=result,
            )

    def _report_late_cleanup_result(self, task: asyncio.Task[Any]) -> None:
        """Report a forced finalizer that settles after the hard deadline."""
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "WebRTC cleanup task %s failed",
                task.get_name(),
                exc_info=error,
            )

    async def _stop_managed_session(self, key: int, force: bool) -> None:
        """Route drain teardown through the manager's keyed stop ownership."""
        await self._manager.remove(key, force=force)


async def _shutdown_standalone_webrtc(  # noqa: C901 - independent cleanup stages
    *,
    site: Any,
    runner: Any,
    gate: CapacityGate[int],
    active_sessions: dict[int, Any],
    routes: WebRTCRoutes,
    manager: SessionManager[int],
    drain_timeout_s: float,
    force_shutdown_timeout_s: float,
) -> None:
    """Drain sessions even when the standalone HTTP listener fails to stop."""
    gate.start_draining()
    listener_error: Exception | None = None
    body_error: BaseException | None = None

    def record_error(exc: BaseException) -> None:
        nonlocal listener_error, body_error
        if not isinstance(exc, Exception):
            if body_error is None:
                body_error = exc
            return
        if listener_error is None:
            listener_error = exc
        else:
            logger.warning("Standalone WebRTC listener cleanup also failed")

    try:
        await site.stop()
    except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        record_error(exc)
    try:
        await runner.cleanup()
    except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        record_error(exc)
    try:
        await gate.drain(
            lambda: tuple(active_sessions.items()),
            drain_timeout_s=max(drain_timeout_s, 0.0),
            force_after=True,
            force_timeout_s=max(force_shutdown_timeout_s, 0.0),
            stop_for_key=routes._stop_managed_session,
        )
    except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        if body_error is None:
            body_error = exc
    try:
        await routes.cancel_cleanup_tasks(timeout_s=max(force_shutdown_timeout_s, 0.0))
    except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        if body_error is None:
            body_error = exc
    sweep_scope = RuntimeTaskScope(
        owner_label="standalone-webrtc-shutdown",
        member_name=_STANDALONE_SWEEP_TASK,
        cohort=_STANDALONE_SWEEP_COHORT,
        logger=logger,
        failure_message="Standalone WebRTC session sweep failed",
        drop_if_closed=False,
    )
    try:
        try:
            sweep_task = sweep_scope.create_task(
                manager.stop_all(force=True),
                task_name="easycat-standalone-webrtc-session-sweep",
            )
            assert sweep_task is not None
            _retain_standalone_sweep_scope(sweep_scope, sweep_task)
            swept = await wait_for_owned_future(
                sweep_task,
                timeout_s=max(force_shutdown_timeout_s, 0.0),
            )
            report_error = _standalone_sweep_error(
                swept=swept,
                sweep_task=sweep_task,
                timeout_s=force_shutdown_timeout_s,
            )
            body_error = body_error or report_error
        finally:
            await sweep_scope.release_standalone_if_empty()
    except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        if body_error is None:
            body_error = exc

    if body_error is not None:
        raise body_error
    if listener_error is not None:
        raise listener_error


async def serve(
    app: VoiceApp,
    config: BrowserServerConfig,
    *,
    per_session: PerSession | None = None,
    stop: asyncio.Event,
    show_transcript: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """Give each browser that connects its own session, until ``stop`` is set.

    ``on_ready`` is called once, when the server accepts callers. When it stops, it
    gives the bot ``config.drain_timeout_s`` to finish its sentence in each call.
    """
    settings = config.signaling_config()
    auth = config.auth()
    enforce_bind_guard(config.host, auth=auth, unsafe_allow_no_auth=config.unsafe_allow_no_auth)
    web = require_module("aiohttp.web", extra="browser", purpose="WebRTC signaling")
    manager: SessionManager[int] = SessionManager()
    gate: CapacityGate[int] = CapacityGate(settings.max_sessions)
    active_sessions: dict[int, Any] = {}
    routes = WebRTCRoutes(
        settings,
        auth=auth,
        open_session=partial(open_session, app, per_session),
        gate=gate,
        manager=manager,
        show_transcript=show_transcript,
        active_session_objs=active_sessions,
    )

    http = web.Application()
    OperationalEndpoints(gate, auth=auth).add_to(http, web=web)
    routes.register(http, web=web)
    runner = web.AppRunner(http)

    async def start_site(bind_host: str) -> Any:
        site = web.TCPSite(runner, bind_host, settings.port)
        await site.start()
        return site

    try:
        await runner.setup()
        site = await authorized_bind(
            config.host,
            auth=auth,
            unsafe_allow_no_auth=config.unsafe_allow_no_auth,
            binder=start_site,
        )
    except BaseException:
        await runner.cleanup()
        raise
    try:
        if on_ready is not None:
            on_ready()
        await stop.wait()
    finally:
        await _shutdown_standalone_webrtc(
            site=site,
            runner=runner,
            gate=gate,
            active_sessions=active_sessions,
            routes=routes,
            manager=manager,
            drain_timeout_s=config.drain_timeout_s,
            force_shutdown_timeout_s=config.force_shutdown_timeout_s,
        )
