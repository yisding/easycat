"""WebTransport (HTTP/3 over QUIC) transport.

Sits between :class:`~easycat.transports.websocket.WebSocketTransport` and
:class:`~easycat.transports.webrtc.WebRTCTransport`:

* vs. WebSocket: no cross-stream head-of-line blocking, faster handshake,
  connection migration when the client's IP changes.
* vs. WebRTC: a much smaller browser API (no SDP/ICE) and we keep PCM16
  end-to-end.

Public entry points:

* :class:`WebTransportServer` — multi-client aioquic server.  Pass a
  ``session_handler`` coroutine and one is invoked per client with a
  fully-wired :class:`WebTransportConnectionTransport` ready to plug into
  ``app.session(...)``.  Use this lower-level form when you need custom
  per-client orchestration beyond the config helper.
* :class:`WebTransportTransport` — single-client server.  Implements the
  :class:`~easycat.providers.Transport` protocol directly, mirroring
  :class:`~easycat.transports.websocket.WebSocketTransport`'s ergonomics for
  one-shot deployments.  Under the hood it just spins up a
  :class:`WebTransportServer` with a one-session handler.
* :class:`WebTransportConnectionTransport` — per-session
  :class:`~easycat.providers.Transport`.  Yielded by the server to your
  handler; you normally don't construct this yourself.

Wire protocol
-------------
Each peer opens its **own** bidirectional QUIC streams; we never share a
stream's two halves between application directions.  The first byte on every
stream is a 1-byte tag that identifies its purpose:

``0x01`` — **audio stream**

  * server→client: ``[1-byte 0x01][4-byte BE sample-rate][raw PCM16…]``.  The
    rate is **inline** (not a separate control message) so the client can
    never play TTS at the wrong rate by racing a cross-stream
    ``audio_format`` against the audio bytes.  The rate is constant for a
    stream's lifetime; a TTS sample-rate change FINs the current stream and
    opens a fresh one whose header carries the new rate.
  * client→server: ``[1-byte 0x01][4-byte BE sample-rate][raw PCM16…]``.
    Symmetric with server→client: the mic rate is **inline**, not a separate
    ``config`` control message, so it can never race the audio bytes on an
    independent QUIC stream and have early mic PCM wrapped at the wrong rate.
    The rate is constant for a stream's lifetime; a re-opened audio stream
    re-reads its own header.

``0x02`` — **control stream** — repeated ``[4-byte BE length][UTF-8 JSON]`` frames.

The client opens two streams (audio + control) and writes mic PCM /
client-side control messages there.  The server, in turn, opens its own audio
and control streams via :meth:`H3Connection.create_webtransport_stream` and
writes TTS audio / server-side control messages there.  The browser
demultiplexes server-opened streams via ``incomingBidirectionalStreams`` and
reads the tag byte to dispatch.  Control message shapes mirror
:class:`~easycat.transports.websocket.WebSocketTransport`:

* server→client: ``{"type":"ready"}`` (the outbound sample rate travels
  inline on the audio stream, see above — there is no ``audio_format``
  control message)
* client→server: ``{"type":"start"}``, ``{"type":"stop"}``.  A
  ``{"type":"config","sample_rate":N}`` frame is still accepted for
  backward tolerance but is informational only — the mic rate travels
  inline on the audio stream (see above), not via this frame.

Loss behaviour (v1)
-------------------
All-reliable streams, no datagrams, no application NACK.  Within a single
stream, a packet loss costs ~1 RTT to recover (typically 30-100 ms), which is
what an application-level NACK round-trip would cost anyway.  The win over
WebSocket is that audio and control are independent QUIC streams: control
traffic never stalls audio (or vice versa), and each direction of a
bidirectional stream has independent flow control.  The flip side of
independent streams is that there is **no cross-stream ordering**, which is
why the sample rate is carried inline on the audio stream — in *both*
directions — rather than as a separate control frame.

Connection bounding
-------------------
``max_concurrent_sessions`` bounds accepted WebTransport *sessions* (each
backed by a handler task + queues).  A QUIC connection that completes the
TLS/QUIC handshake but never sends a valid CONNECT (or targets a wrong
``:path`` and gets a 404/503) holds no session resources and is torn down by
QUIC's ``idle_timeout`` (``_IDLE_TIMEOUT_SEC``); that timeout is the only
bound on such lingering connections.

Authentication and bind safety
------------------------------
The default bind is loopback-only. A non-loopback bind requires
``auth_token`` unless ``unsafe_allow_no_auth=True`` is set explicitly.
Token-bearing servers authorize the HTTP/3 CONNECT request before allocating a
session. ``Authorization: Bearer`` is the default credential path;
``?token=`` is accepted only with ``allow_query_token=True`` for browser
clients that cannot set arbitrary CONNECT headers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from easycat._internal.concurrency import LifecycleGate
from easycat._internal.event_tasks import RuntimeTaskScope
from easycat._internal.extras import require_module
from easycat._internal.net import normalize_auth_token
from easycat._internal.task_scope import RuntimeScope
from easycat.audio.format import AudioChunk, AudioFormat
from easycat.transports._webtransport_connection import WebTransportConnectionTransport
from easycat.transports._webtransport_h3 import (
    _preflight_aioquic_backpressure_api,
    _protocol_factory,
)
from easycat.transports.base import (
    _DEGRADED_EXTRA_CLIENT_REJECTED,
    AudioQueueMixin,
    make_version_info,
)
from easycat.transports.webtransport_config import (
    WebTransportTransportConfig,
    _build_quic_configuration,
)

if TYPE_CHECKING:
    from aioquic.asyncio.server import QuicServer

    from easycat._internal.auth import AuthPolicy

logger = logging.getLogger(__name__)


async def _await_with_hard_timeout(
    future: asyncio.Task[object],
    *,
    timeout_s: float,
) -> bool:
    """Await cleanup without waiting for cancellation-resistant work.

    ``asyncio.wait_for`` requests cancellation at its deadline but then waits
    for cancellation cleanup. A user session handler is allowed to catch
    ``CancelledError``, so use ``asyncio.wait`` and retain any survivor in a
    background ledger instead. The owner still retains its primary resource
    reference and refuses restart until a later ``stop()`` completes cleanup.
    """
    try:
        done, _pending = await asyncio.wait({future}, timeout=max(timeout_s, 0.0))
    except asyncio.CancelledError:
        future.cancel()
        raise
    if future in done:
        await future
        return True
    future.cancel()
    # Give cooperative cleanup one event-loop turn without waiting for a
    # coroutine that intentionally ignores cancellation. The caller's runtime
    # scope retains the exact future for a later retry.
    await asyncio.sleep(0)
    return False


_WEBTRANSPORT_HANDLER_TASK_NAME = "webtransport_handler"
_WEBTRANSPORT_HANDLER_COHORT = "transport-handlers"
_WEBTRANSPORT_LISTENER_TASK_NAME = "webtransport_listener_close"
_WEBTRANSPORT_LISTENER_COHORT = "transport-listener"


# Type alias for the user-supplied per-session handler. Module-private — not
# part of the public surface.
_SessionHandler = Callable[["WebTransportConnectionTransport"], Awaitable[None]]


# ── Multi-client server ────────────────────────────────────────────


class WebTransportServer:
    """Multi-client WebTransport server.

    Wraps :func:`aioquic.asyncio.serve` and dispatches each accepted
    WebTransport session to ``session_handler``.  Each handler invocation
    receives a fresh :class:`WebTransportConnectionTransport` ready to be
    passed to :meth:`VoiceApp.session <easycat.app.VoiceApp.session>`.

    Example::

        async def handle(transport: WebTransportConnectionTransport) -> None:
            session = app.session(transport)
            async with manager.connection(id(transport), session, show_transcript=True):
                await transport.wait_closed()

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            handle,
        )
        await server.start()
        await stop_event.wait()
        await server.stop()
    """

    def __init__(
        self,
        config: WebTransportTransportConfig,
        session_handler: _SessionHandler,
    ) -> None:
        self._config = config
        self._session_handler = session_handler
        self._server: QuicServer | None = None
        # A cancellation-resistant ``wait_closed()`` must remain owned by this
        # exact bound-server generation. Retrying it through a fresh call can
        # overlap two listener waiters against the same aioquic server.
        self._server_wait_closed_task: asyncio.Task[object] | None = None
        self._handler_task_scope = RuntimeTaskScope(
            owner_label="webtransport-server-handlers",
            member_name=_WEBTRANSPORT_HANDLER_TASK_NAME,
            cohort=_WEBTRANSPORT_HANDLER_COHORT,
            logger=logger,
            failure_message="WebTransport session handler failed",
            drop_if_closed=False,
        )
        self._listener_task_scope = RuntimeTaskScope(
            owner_label="webtransport-server-listener",
            member_name=_WEBTRANSPORT_LISTENER_TASK_NAME,
            cohort=_WEBTRANSPORT_LISTENER_COHORT,
            logger=logger,
            failure_message="WebTransport listener close failed",
            drop_if_closed=False,
        )
        self._detached_listener_task_scope = RuntimeTaskScope(
            owner_label="webtransport-detached-listener",
            member_name=_WEBTRANSPORT_LISTENER_TASK_NAME,
            cohort=_WEBTRANSPORT_LISTENER_COHORT,
            logger=logger,
            failure_message="Detached WebTransport listener close failed",
            drop_if_closed=False,
        )
        # A handler task can finish after its transport's disconnect fails.
        # Keep the exact transport reachable so stop() can retry that owned
        # cleanup instead of discarding it with the completed handler task.
        self._pending_transport_cleanup: set[WebTransportConnectionTransport] = set()
        self._started = False
        # Protocol admission is distinct from the bound-server handle: stop()
        # closes it synchronously before snapshotting handlers, so a queued
        # post-accept callback cannot create work after that ownership cut.
        self._accepting_sessions = False
        self._lifecycle = LifecycleGate(type(self).__name__)
        self._cleanup_error: Exception | None = None
        token = normalize_auth_token(config.auth_token)
        if token is None:
            self._auth_policy: AuthPolicy | None = None
        else:
            from easycat._internal.auth import BearerTokenAuth

            self._auth_policy = BearerTokenAuth(
                token=token,
                allow_query_token=config.allow_query_token,
            )
        # Called for each client that is turned away because the server is full.
        self._on_client_refused: Callable[[], None] | None = None
        # Per-session transports need media settings, never the server secret.
        self._session_config = replace(config, auth_token=None)

    @property
    def _handler_tasks(self) -> set[asyncio.Task[Any]]:
        """Compatibility view of currently owned session-handler tasks."""
        return set(self._handler_task_scope.tasks())

    def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach session-handler work beneath an application lifecycle."""
        self._handler_task_scope.attach(parent, name=name)
        scope = self._handler_task_scope.scope
        assert scope is not None
        self._listener_task_scope.bind(scope)

    async def _release_standalone_task_scopes(self) -> None:
        """Close empty standalone roots used by handlers and listener wait."""
        await self._listener_task_scope.release_standalone_if_empty()
        await self._detached_listener_task_scope.release_standalone_if_empty()
        await self._handler_task_scope.release_standalone_if_empty()

    def _bind_runtime_scope(self, scope: RuntimeScope) -> None:
        """Share an already-created handler scope owned by a wrapper."""
        self._handler_task_scope.bind(scope)
        self._listener_task_scope.bind(scope)

    def _can_accept_session(self) -> bool:
        """Capacity gate consulted by the protocol *before* it sends the 200.

        Single-threaded event loop + synchronous CONNECT handling means the
        check and the subsequent ``_dispatch_session`` task creation are
        atomic relative to each other (no TOCTOU).
        """
        return (
            self._started
            and self._accepting_sessions
            and len(self._handler_tasks) + len(self._pending_transport_cleanup)
            < self._config.max_concurrent_sessions
        )

    def _admit_session(self) -> bool:
        """Answer the protocol's question, and report a client that is turned away."""
        admitted = self._can_accept_session()
        if not admitted and self._on_client_refused is not None:
            self._on_client_refused()
        return admitted

    def _dispatch_session(self, transport: WebTransportConnectionTransport) -> None:
        """Accept a new session or reject it when the concurrency cap is hit.

        Invoked synchronously from the aioquic protocol when a CONNECT-
        webtransport handshake completes.  The protocol already gates on
        :meth:`_can_accept_session` *before* the 200, so a healthy path never
        reaches the cap branch below — it is kept purely as defense-in-depth
        (and for the direct unit test) in case this is ever driven without
        the pre-200 check.
        """
        if not self._started or not self._accepting_sessions:
            logger.warning("Rejecting WebTransport session — server is not accepting sessions")
            transport.force_close(reason="server not accepting sessions")
            return
        owned_sessions = len(self._handler_tasks) + len(self._pending_transport_cleanup)
        if owned_sessions >= self._config.max_concurrent_sessions:
            logger.warning(
                "Rejecting WebTransport session — %d concurrent cap reached",
                self._config.max_concurrent_sessions,
            )
            # ``disconnect()`` is a no-op pre-``connect()`` (it early-returns
            # on ``_connected is False``), so it would leave the over-cap
            # connection alive until idle timeout.  Force a CONNECTION_CLOSE
            # now so the cap is actually enforced.
            transport.force_close(reason="session cap reached")
            return
        task = self._handler_task_scope.create_task(
            self._run_handler(transport),
            task_name=f"webtransport-session-{id(transport)}",
        )
        assert task is not None

    async def start(self) -> None:
        async with self._lifecycle.enter("start") as entered:
            if not entered:
                return
            await self._start_unlocked()

    async def _start_unlocked(self) -> None:
        """Start while the caller holds the lifecycle gate."""
        if self._cleanup_error is not None:
            raise RuntimeError(
                "WebTransportServer cannot start because previous cleanup is "
                "incomplete; call stop() again to retry cleanup"
            ) from self._cleanup_error
        if self._started:
            return
        if (
            self._server is not None
            or self._server_wait_closed_task is not None
            or self._handler_tasks
            or self._pending_transport_cleanup
        ):
            raise RuntimeError(
                "WebTransportServer cannot start while previous resources "
                "remain; call stop() again to retry cleanup"
            )
        self._accepting_sessions = False
        from easycat._internal.auth import authorized_bind, enforce_bind_guard

        enforce_bind_guard(
            self._config.host,
            auth=self._auth_policy,
            unsafe_allow_no_auth=self._config.unsafe_allow_no_auth,
        )
        quic_config = _build_quic_configuration(self._config.certfile, self._config.keyfile)
        _preflight_aioquic_backpressure_api()

        factory = _protocol_factory(
            accept_path=self._config.path,
            on_session=self._dispatch_session,
            can_accept=self._admit_session,
            session_config=self._session_config,
            auth_policy=self._auth_policy,
        )
        aioquic_server = require_module(
            "aioquic.asyncio.server",
            extra="webtransport",
            purpose="WebTransport transport",
        )
        self._server = await authorized_bind(
            self._config.host,
            auth=self._auth_policy,
            unsafe_allow_no_auth=self._config.unsafe_allow_no_auth,
            binder=lambda bind_host: aioquic_server.serve(
                bind_host,
                self._config.port,
                configuration=quic_config,
                create_protocol=factory,
            ),
        )
        self._started = True
        self._accepting_sessions = True
        logger.info(
            "WebTransport server listening on https://%s:%d%s",
            self._config.host,
            self._config.port,
            self._config.path,
        )

    async def _run_handler(self, transport: WebTransportConnectionTransport) -> None:
        try:
            await transport.connect()
            await self._session_handler(transport)
        except Exception:
            logger.exception("WebTransport session handler raised")
        finally:
            try:
                await transport.disconnect()
            except asyncio.CancelledError as exc:
                self._record_handler_cleanup_failure(transport, exc)
                raise
            except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
                self._record_handler_cleanup_failure(transport, exc)

    def _record_handler_cleanup_failure(
        self,
        transport: WebTransportConnectionTransport,
        exc: Exception | asyncio.CancelledError,
    ) -> None:
        """Retain retryable handler cleanup without swallowing process control."""
        # A completed handler task is removed from _handler_tasks, so retain
        # the exact transport separately until server stop can retry it.
        self._pending_transport_cleanup.add(transport)
        cleanup_error = transport._disconnect_cleanup_error
        if cleanup_error is None:
            cleanup_error = (
                exc
                if isinstance(exc, Exception)
                else RuntimeError(
                    "WebTransport handler disconnect was interrupted by cancellation"
                )
            )
        if self._cleanup_error is None:
            self._cleanup_error = cleanup_error
        logger.debug("Error while disconnecting WebTransport session", exc_info=exc)

    async def stop(self) -> None:
        async with self._lifecycle.enter("stop") as entered:
            if not entered:
                return
            try:
                await self._stop_unlocked()
            except asyncio.CancelledError:
                self._started = False
                self._cleanup_error = RuntimeError(
                    "WebTransportServer stop was interrupted by cancellation"
                )
                raise

    async def _retry_pending_transport_cleanup(self) -> list[Exception]:
        """Retry exact transports retained after handler disconnect failure."""
        cleanup_errors: list[Exception] = []
        for transport in list(self._pending_transport_cleanup):
            try:
                await transport.disconnect()
            except asyncio.CancelledError:
                # The connection transport retains its own interrupted-cleanup
                # ledger. Keep it in the server ledger and preserve caller
                # cancellation through stop().
                raise
            except Exception as exc:
                logger.exception(
                    "WebTransport retained session cleanup failed",
                    exc_info=exc,
                )
                cleanup_errors.append(exc)
            else:
                self._pending_transport_cleanup.discard(transport)
        return cleanup_errors

    async def _cancel_and_reap_handler_tasks(self) -> list[Exception]:
        """Cancel handlers without letting an uncooperative one wedge ``stop``.

        Keep a task that outlives the hard shutdown budget in
        ``_handler_tasks``. That ownership blocks restart and lets a later
        ``stop()`` retry cancellation after the user handler becomes
        cooperative.
        """
        current = asyncio.current_task()
        tasks = [task for task in self._handler_task_scope.tasks() if task is not current]
        for task in tasks:
            task.cancel()
        if not tasks:
            return []
        done, pending = await asyncio.wait(
            tasks,
            timeout=max(self._config.force_shutdown_timeout_s, 0.0),
        )
        if done:
            # Reap completed tasks so an exception that races teardown does
            # not become an unobserved task exception.
            await asyncio.gather(*done, return_exceptions=True)
            for task in done:
                self._handler_task_scope.discard_task(task)
        if not pending:
            return []
        timeout_error = RuntimeError(
            "WebTransport session handler(s) did not stop within "
            f"force_shutdown_timeout_s={self._config.force_shutdown_timeout_s}s"
        )
        logger.warning("WebTransport server: %s", timeout_error)
        return [timeout_error]

    async def _wait_for_server_close(self, wait_closed: Callable[[], Awaitable[object]]) -> bool:
        """Await one listener-close task at a time across ``stop()`` retries."""
        task = self._server_wait_closed_task
        if task is not None and task.done():
            self._server_wait_closed_task = None
            if not task.cancelled():
                try:
                    task.result()
                except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                    # The preceding stop already surfaced this listener
                    # failure. It is now safe to make one fresh retry because
                    # the old waiter is complete, not concurrent.
                    pass
                else:
                    self._listener_task_scope.discard_task(task)
                    self._detached_listener_task_scope.discard_task(task)
                    await self._listener_task_scope.release_standalone_if_empty()
                    await self._detached_listener_task_scope.release_standalone_if_empty()
                    return True
            task = None
        if task is None:
            handler_scope = self._handler_task_scope.scope
            if handler_scope is not None and self._listener_task_scope.scope is None:
                self._listener_task_scope.bind(handler_scope)

            async def await_listener_close() -> object:
                return await wait_closed()

            task = self._listener_task_scope.create_task(
                await_listener_close(),
                task_name="webtransport-listener-close",
            )
            assert task is not None
            self._server_wait_closed_task = task
        closed = await _await_with_hard_timeout(
            task,
            timeout_s=self._config.force_shutdown_timeout_s,
        )
        if closed:
            self._server_wait_closed_task = None
            self._listener_task_scope.discard_task(task)
            self._detached_listener_task_scope.discard_task(task)
            await self._listener_task_scope.release_standalone_if_empty()
            await self._detached_listener_task_scope.release_standalone_if_empty()
        elif not self._listener_task_scope.owns_root:
            self._listener_task_scope.discard_task(task)
            self._detached_listener_task_scope.adopt_task(task)
        return closed

    async def _stop_unlocked(self) -> None:
        """Stop while the caller holds the lifecycle gate."""
        # Close admission before inspecting/snapshotting handlers. Protocol
        # callbacks are synchronous on this event loop, so every dispatch after
        # this line observes rejection and force-closes its accepted transport.
        self._accepting_sessions = False
        if (
            not self._started
            and self._server is None
            and self._server_wait_closed_task is None
            and not self._handler_tasks
            and not self._pending_transport_cleanup
            and self._cleanup_error is None
        ):
            await self._release_standalone_task_scopes()
            return
        self._started = False
        # Tear down in-flight handlers, but never await the current task
        # (which can happen if a handler calls back into ``stop()``). A
        # user handler can catch cancellation, so retain a survivor rather
        # than waiting forever or losing its cleanup ownership.
        cleanup_errors = await self._cancel_and_reap_handler_tasks()
        cleanup_errors.extend(await self._retry_pending_transport_cleanup())
        server = self._server
        server_cleanup_errors: list[Exception] = []
        if server is not None:
            try:
                server.close()
            except Exception as exc:
                logger.exception("WebTransport server close failed", exc_info=exc)
                server_cleanup_errors.append(exc)
            wait_closed = getattr(server, "wait_closed", None)
            if wait_closed is not None:
                try:
                    closed = await self._wait_for_server_close(wait_closed)
                except Exception as exc:
                    logger.exception("WebTransport server wait_closed failed", exc_info=exc)
                    server_cleanup_errors.append(exc)
                else:
                    if not closed:
                        timeout_error = RuntimeError(
                            "WebTransport listener did not close within "
                            "force_shutdown_timeout_s="
                            f"{self._config.force_shutdown_timeout_s}s"
                        )
                        logger.warning("WebTransport server: %s", timeout_error)
                        server_cleanup_errors.append(timeout_error)
            if not server_cleanup_errors and self._server is server:
                self._server = None
        cleanup_errors.extend(server_cleanup_errors)
        self._cleanup_error = cleanup_errors[0] if cleanup_errors else None
        if cleanup_errors:
            raise cleanup_errors[0]
        await self._release_standalone_task_scopes()

    async def serve_forever(self) -> None:
        """Convenience: start the server and block until cancelled."""
        await self.start()
        try:
            await asyncio.Event().wait()
        finally:
            await self.stop()


# ── Single-client convenience wrapper ─────────────────────────────


class WebTransportTransport(AudioQueueMixin):
    """Single-client server :class:`~easycat.providers.Transport`.

    Parallels :class:`~easycat.transports.websocket.WebSocketTransport`'s
    shape: implements the Transport protocol directly, accepts at most one
    client.  Internally hosts a :class:`WebTransportServer` with a one-shot
    handler; once a client connects, ``send_audio`` / ``clear_audio`` /
    ``receive_audio`` delegate straight to the per-session
    :class:`WebTransportConnectionTransport` — no extra buffering between
    this outer transport and the inner session.

    For multi-client deployments, prefer ``app.serve("webtransport", ...)``; drop to
    :class:`WebTransportServer` only when you need custom per-client
    orchestration.
    """

    transport_kind = "webtransport"
    default_echo_cancellation_enabled = (
        WebTransportTransportConfig.default_echo_cancellation_enabled
    )

    def __init__(self, config: WebTransportTransportConfig | None = None) -> None:
        self._config = config or WebTransportTransportConfig()
        self._audio_format = self._config.audio_format
        # We don't push into the mixin's ``_in_queue`` (``receive_audio``
        # below delegates), but ``_init_audio_queue`` also sets up
        # ``_connected`` and ``_client_connected`` which we do use.
        self._init_audio_queue(
            self._config.max_pending_chunks,
            self._config.max_pending_bytes,
        )
        self._server: WebTransportServer | None = None
        self._server_runtime_scope: RuntimeScope | None = None
        self._active: WebTransportConnectionTransport | None = None
        self._lifecycle = LifecycleGate(type(self).__name__)
        # ``_event_bus`` comes from ``AudioQueueMixin`` (``_init_audio_queue``
        # above).  Session attaches it post-construction
        # (``_maybe_attach_event_bus``); ``connect``'s ``handle`` closure
        # forwards it to the inner per-session transport so degraded events
        # still reach the journal in the single-client path.

    @property
    def audio_format(self) -> AudioFormat:
        return self._audio_format

    def _adopt_connection(self, transport: WebTransportConnectionTransport) -> None:
        """Let what an accepted client reports reach the session of this wrapper."""
        if self._event_bus is not None:
            transport.set_event_bus(self._event_bus)
        if self._easycat_session_id is not None:
            transport.set_session_id(self._easycat_session_id)
        scope = self._emit_scope
        if scope is not None:
            transport._bind_runtime_scope(scope)

    def _bind_server_runtime(self, server: WebTransportServer) -> None:
        """Attach the internal server's handler work to this transport."""
        scope = self._emit_scope
        if scope is not None:
            server_scope = self._server_runtime_scope
            if server_scope is None:
                server_scope = scope.create_child("webtransport-server-runtime")
                self._server_runtime_scope = server_scope
            server._bind_runtime_scope(server_scope)

    async def connect(self) -> None:
        async with self._lifecycle.enter("connect") as entered:
            if not entered:
                return
            await self._connect_unlocked()

    async def _connect_unlocked(self) -> None:
        """Connect while the wrapper lifecycle lock is held."""
        if self._connected:
            return
        if self._server is not None:
            if (
                self._server._cleanup_error is not None
                or self._server._server is not None
                or self._server._started
            ):
                raise RuntimeError(
                    "WebTransport server cleanup is incomplete; call disconnect() "
                    "again before reconnecting"
                )
            self._server = None
        self._reset_audio_queue()
        # If a previous run set the event, clear it so receive_audio waits
        # for *this* run's client.
        self._client_connected.clear()

        async def handle(transport: WebTransportConnectionTransport) -> None:
            self._adopt_connection(transport)
            self._active = transport
            self._client_connected.set()
            try:
                await transport.wait_closed()
            finally:
                self._active = None
                # The client went away while we're still serving. Reset
                # the "client connected" signal so a later
                # ``wait_for_client()`` blocks for the *next* client and
                # ``receive_audio()`` doesn't wake up to a cleared
                # ``_active`` and return early. Skip this when
                # ``disconnect()`` is tearing us down: it deliberately
                # sets the event (with ``_connected`` already False) to
                # release waiters, and clearing it here would re-block them.
                if self._connected:
                    self._client_connected.clear()

        # Pin the wrapped server to a single session so an over-cap client is
        # rejected at accept time (the server force-closes it) instead of
        # lingering behind the one-session ``handle`` closure above.
        single_client_config = replace(self._config, max_concurrent_sessions=1)
        server = WebTransportServer(single_client_config, handle)
        server._on_client_refused = self._report_extra_client
        self._bind_server_runtime(server)
        self._server = server
        try:
            await server.start()
        except BaseException:
            if (
                not server._started
                and server._server is None
                and server._cleanup_error is None
                and self._server is server
            ):
                self._server = None
            raise
        if self._server is not server:
            raise RuntimeError("WebTransport server ownership changed during connect")
        self._connected = True

    def _report_extra_client(self) -> None:
        self._emit_degraded(
            _DEGRADED_EXTRA_CLIENT_REJECTED,
            "rejected additional client; one session at a time",
        )

    async def disconnect(self) -> None:
        async with self._lifecycle.enter("disconnect") as entered:
            if not entered:
                return
            await self._disconnect_unlocked()

    async def _disconnect_unlocked(self) -> None:
        """Disconnect while the wrapper lifecycle lock is held."""
        if not self._connected and self._server is None:
            return
        self._connected = False
        # Unblock any ``receive_audio`` caller that is waiting for the first
        # client — they'll see ``_connected`` is False and exit cleanly.
        self._client_connected.set()
        server = self._server
        if server is not None:
            await server.stop()
            if self._server is server:
                self._server = None
        self._active = None

    async def send_audio(self, chunk: AudioChunk) -> bool:
        active = self._active
        if not self._connected or active is None:
            return False
        return await active.send_audio(chunk)

    async def clear_audio(self) -> None:
        active = self._active
        if active is not None:
            await active.clear_audio()

    async def receive_audio(self):
        """Yield inbound audio chunks once a client connects.

        Blocks on ``_client_connected`` until the first session arrives, then
        forwards directly from the inner connection transport — no
        intermediate queue.  Exits cleanly when the session ends or
        ``disconnect()`` runs before any client arrives.
        """
        await self._client_connected.wait()
        active = self._active
        if not self._connected or active is None:
            return
        async for chunk in active.receive_audio():
            yield chunk

    def version_info(self) -> dict[str, str]:
        return make_version_info("webtransport", "aioquic", api_version="h3")
