"""Browser (WebRTC) server: one EasyCat session per accepted offer.

:class:`WebRTCRoutes` holds the signaling routes and the sessions they start.
:func:`serve_webrtc_config_sessions` runs them on their own HTTP listener, next to
the operational endpoints, and drains the sessions at shutdown. The config, stats,
health, root and CORS handlers are shared with the single-peer
:class:`~easycat.transports.webrtc.WebRTCTransport` through
:class:`~easycat.transports.webrtc_signaling.WebRTCSignalingHandlers`.

aiohttp and aiortc are imported only when a server starts, so
``import easycat.server`` stays light.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from easycat._internal.event_tasks import RuntimeTaskScope, wait_for_owned_future
from easycat._internal.teardown_budgets import (
    SERVER_DRAIN_TIMEOUT_S,
    STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
)
from easycat.server.session_manager import SessionStopReport, log_session_stop_failures
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.webrtc_signaling import WebRTCSignalingHandlers
from easycat.transports.webrtc_stats import WebRTCStatsState

if TYPE_CHECKING:
    from easycat._internal.auth import AuthPolicy
    from easycat.config import EasyConfig
    from easycat.server.capacity import CapacityGate
    from easycat.server.session_manager import SessionManager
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

# Per-connection factory seam (NO ``ConnectionContext`` type): a per-transport
# ``Callable[[WebRTCTransport], EasyConfig | Session]``.
WebRTCConfigFactory = Callable[["WebRTCTransport"], "EasyConfig | Session"]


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
        config_factory: WebRTCConfigFactory,
        gate: CapacityGate[int],
        manager: SessionManager[int],
        runtime_feedback: bool = True,
        active_session_objs: dict[int, Any] | None = None,
    ) -> None:
        self._config = config
        self._auth = auth
        self._config_factory = config_factory
        self._gate = gate
        self._manager = manager
        self._runtime_feedback = runtime_feedback
        self._active_session_objs = active_session_objs
        # Per-server stats rate-limit / record state, shared with each lazily
        # built signaling-handlers instance (see ``_signaling``). Per-server (not
        # per-request), matching the previous behavior exactly.
        self._stats_state = WebRTCStatsState()
        # Set by ``register`` when a bundled client is served so ``handle_root``
        # redirects to it (mirrors ``WebRTCTransport._has_bundled_client``).
        self._has_bundled_client = False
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
        # aiohttp.web, resolved lazily inside ``register``.
        self._web: Any = None

    # ── Registration ─────────────────────────────────────────────────

    def register(self, app: Any, *, web: Any) -> None:
        """Add the signaling routes, the root and the static client to ``app``."""
        self._web = web
        app.router.add_post("/offer", self.handle_offer)
        app.router.add_post("/stats", self.handle_stats)
        app.router.add_get("/config", self.handle_config)
        app.router.add_get("/health", self.handle_health)
        app.router.add_options("/offer", self.handle_cors_preflight)
        app.router.add_options("/stats", self.handle_cors_preflight)
        app.router.add_options("/config", self.handle_cors_preflight)
        # The root redirect comes before the catch-all static mount.
        app.router.add_get("/", self.handle_root)
        self._add_static_client(app)

    def _add_static_client(self, app: Any) -> None:
        """Serve ``static_dir``, or the bundled browser client, from ``/``."""
        static_dir = self._config.static_dir
        if static_dir == WebRTCTransportConfig._USE_BUNDLED:
            static_dir = WebRTCTransportConfig._BUNDLED_STATIC_DIR
        if static_dir is None:
            return
        static_path = Path(static_dir)
        if not static_path.is_dir():
            logger.warning(
                "Configured static_dir '%s' does not exist or is not a directory; "
                "static file serving is disabled",
                static_path,
            )
            return
        self._has_bundled_client = (static_path / "webrtc_client.html").is_file()
        app.router.add_static("/", static_path)
        logger.info("Serving static files from %s", static_path)

    # ── Shared stateless signaling surface ───────────────────────────

    def _signaling(self) -> WebRTCSignalingHandlers:
        """Build the shared stateless signaling surface from current state.

        The config / stats / health / root / cors handlers and their CORS / auth
        / stats helpers live ONCE in
        :class:`~easycat.transports.webrtc_signaling.WebRTCSignalingHandlers`; this
        builds it fresh from the live ``_web`` / ``_has_bundled_client`` (set in
        :meth:`register`). The per-server rate-limit / record state persists
        across calls via the shared ``self._stats_state``.
        """
        return WebRTCSignalingHandlers(
            self._config,
            web=self._web,
            auth=self._auth,
            stats=self._stats_state,
            has_bundled_client=self._has_bundled_client,
            health_payload=self._build_health_payload,
        )

    def _build_health_payload(self) -> dict[str, Any]:
        """Capacity JSON spanning the shared gate (the routes' ``/health`` body)."""
        return {
            "status": "draining" if self._gate.is_draining else "ok",
            "active_sessions": self._gate.active_count,
            "max_sessions": self._config.max_sessions,
        }

    # ── Auth (unified) ───────────────────────────────────────────────

    def _authorized(self, request: Any) -> bool:
        """Authorize ``request`` through the UNIFIED :class:`AuthPolicy` (bool shim)."""
        return self._signaling().authorized(request)

    def _cors_headers(self, request: Any) -> dict[str, str]:
        """Build CORS headers for ``request`` via the shared signaling surface."""
        return self._signaling().cors_headers(request)

    def _unauthorized_response(self, request: Any) -> Any:
        return self._signaling().unauthorized_response(request)

    # ── Offer (genuinely per-peer) ───────────────────────────────────

    async def handle_offer(self, request: Any) -> Any:
        """Reserve capacity, negotiate a real per-offer peer, build a session.

        Rejects with 401 without a valid token and with 503 while draining or at
        capacity. Each accepted offer gets an ISOLATED :class:`WebRTCTransport`
        (the genuine peer connection); the session is tracked on the gate, the
        manager and the active-session map so the drain step can force-stop it.
        """
        from easycat.transports.webrtc import WebRTCTransport

        web = self._web
        auth_reason = self._signaling().auth_reason(request)
        if auth_reason != "allowed":
            self._gate.reject(auth_reason)
            return self._unauthorized_response(request)
        if not self._gate.try_acquire():
            if self._gate.is_draining:
                return self._draining_response(request)
            return web.Response(
                status=503,
                text=json.dumps({"error": "Server is at the configured session limit"}),
                content_type="application/json",
                headers=self._cors_headers(request),
            )

        # The per-offer transport authorizes nothing itself (auth already ran at
        # this unified layer): drop the token + the static dir from its config.
        transport = WebRTCTransport(replace(self._config, static_dir=None, auth_token=None))
        transport._prepare_external_signaling(web)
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

        Awaits ``manager.add`` (which starts the session) before returning so a
        successful ``/offer`` response only follows a started session — matching
        the old serve helper. Returns ``False`` when draining starts while
        ``manager.add`` is suspended; the caller then tears down the negotiated
        peer and returns a 503 response.
        """
        from easycat.config import create_session

        built = self._config_factory(transport)
        if hasattr(built, "start") and hasattr(built, "stop"):
            session = cast("Session", built)
        else:
            session = create_session(built)
        if self._runtime_feedback:
            from easycat.helpers import attach_runtime_feedback

            attach_runtime_feedback(session)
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

    def _draining_response(self, request: Any) -> Any:
        """Build the standard 503 response for an offer crossing shutdown."""
        return self._web.Response(
            status=503,
            text=json.dumps({"error": "Server is shutting down"}),
            content_type="application/json",
            headers=self._cors_headers(request),
        )

    async def _reject_draining_offer(self, request: Any, transport: WebRTCTransport) -> Any:
        """Release a negotiated peer that crossed the server drain boundary."""
        self._gate.reject()
        await transport.disconnect()
        self._gate.release()
        return self._draining_response(request)

    async def _unregister_session(self, key: int) -> None:
        """Untrack a session that failed after being registered."""
        await self._manager.remove(key)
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
        await self._manager.remove(key, force=force)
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

    # ── Config / stats / health / root / cors (shared, stateless) ─────
    # These handlers and their CORS / auth / stats helpers are byte-identical to
    # the singleton transport's, so they live ONCE in
    # ``easycat.transports.webrtc_signaling.WebRTCSignalingHandlers``. These thin
    # delegators keep the routes' public handler names (registered in
    # :meth:`register`) and the private helper names the parity test pins.

    async def handle_config(self, request: Any) -> Any:
        """``GET /config`` — STUN-only unless complete TURN auth is opted in."""
        return await self._signaling().handle_config(request)

    async def handle_stats(self, request: Any) -> Any:
        """``POST /stats`` — sanitize + (optionally) persist a stats snapshot."""
        return await self._signaling().handle_stats(request)

    def _stats_write_permitted(self, request: Any) -> bool:
        return self._signaling().stats_write_permitted(request)

    def _stats_forbidden_response(self, request: Any) -> Any:
        return self._signaling().stats_forbidden_response(request)

    def _stats_quota_response(self, request: Any, message: str) -> Any:
        return self._signaling().stats_quota_response(request, message)

    def _stats_quota_error(self, stats_path: Path, snapshot: dict[str, object]) -> str | None:
        return self._signaling().stats_quota_error(stats_path, snapshot)

    async def handle_health(self, request: Any) -> Any:
        """``GET /health`` — capacity JSON spanning the shared gate."""
        return await self._signaling().handle_health(request)

    async def handle_root(self, request: Any) -> Any:
        """``GET /`` — redirect to the bundled client, else a JSON endpoint hint."""
        return await self._signaling().handle_root(request)

    async def handle_cors_preflight(self, request: Any) -> Any:
        return await self._signaling().handle_cors_preflight(request)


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


async def serve_webrtc_config_sessions(
    config_factory: WebRTCConfigFactory,
    config: WebRTCTransportConfig | None = None,
    *,
    stop_event: asyncio.Event | None = None,
    runtime_feedback: bool = True,
    announce: bool = True,
    unsafe_allow_no_auth: bool = False,
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S,
    force_shutdown_timeout_s: float = STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
) -> None:
    """Serve one EasyCat session per browser WebRTC offer."""
    from easycat._internal.auth import BearerTokenAuth, authorized_bind, enforce_bind_guard
    from easycat._internal.extras import require_module
    from easycat._internal.net import normalize_auth_token
    from easycat._internal.signals import create_shutdown_event
    from easycat.server.capacity import CapacityGate
    from easycat.server.health import OperationalEndpoints
    from easycat.server.session_manager import SessionManager

    settings = config or WebRTCTransportConfig()
    auth_token = normalize_auth_token(settings.auth_token)
    bind_auth = (
        BearerTokenAuth(token=auth_token, allow_query_token=settings.allow_query_token)
        if auth_token is not None
        else None
    )
    enforce_bind_guard(
        settings.host,
        auth=bind_auth,
        unsafe_allow_no_auth=unsafe_allow_no_auth,
    )
    web = require_module("aiohttp.web", extra="browser", purpose="WebRTC signaling")
    manager: SessionManager[int] = SessionManager()
    gate: CapacityGate[int] = CapacityGate(settings.max_sessions)
    active_sessions: dict[int, Any] = {}
    routes = WebRTCRoutes(
        settings,
        auth=bind_auth,
        config_factory=config_factory,
        gate=gate,
        manager=manager,
        runtime_feedback=runtime_feedback,
        active_session_objs=active_sessions,
    )

    app = web.Application()
    OperationalEndpoints(gate, auth=bind_auth).add_to(app, web=web)
    routes.register(app, web=web)
    runner = web.AppRunner(app)

    async def start_site(bind_host: str) -> Any:
        site = web.TCPSite(runner, bind_host, settings.port)
        await site.start()
        return site

    try:
        await runner.setup()
        site = await authorized_bind(
            settings.host,
            auth=bind_auth,
            unsafe_allow_no_auth=unsafe_allow_no_auth,
            binder=start_site,
        )
    except BaseException:
        await runner.cleanup()
        raise
    if announce:
        print(f"\nServer ready. Open http://{settings.host}:{settings.port} in your browser")
        print("Press Ctrl+C to stop.\n")

    event = stop_event or create_shutdown_event()
    try:
        await event.wait()
    finally:
        await _shutdown_standalone_webrtc(
            site=site,
            runner=runner,
            gate=gate,
            active_sessions=active_sessions,
            routes=routes,
            manager=manager,
            drain_timeout_s=drain_timeout_s,
            force_shutdown_timeout_s=force_shutdown_timeout_s,
        )


def run_webrtc_config_server(
    config_factory: WebRTCConfigFactory,
    config: WebRTCTransportConfig | None = None,
    *,
    runtime_feedback: bool = True,
    announce: bool = True,
    unsafe_allow_no_auth: bool = False,
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S,
    force_shutdown_timeout_s: float = STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
) -> None:
    """Run a multi-session WebRTC signaling server synchronously."""
    asyncio.run(
        serve_webrtc_config_sessions(
            config_factory,
            config,
            runtime_feedback=runtime_feedback,
            announce=announce,
            unsafe_allow_no_auth=unsafe_allow_no_auth,
            drain_timeout_s=drain_timeout_s,
            force_shutdown_timeout_s=force_shutdown_timeout_s,
        )
    )
