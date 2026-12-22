"""Socket ownership for telephony media transports.

:class:`TelephonyListenerTransportBase` hosts the media listener and serves one
call after another. :class:`TelephonyConnectionTransportBase` wraps a single
socket that a telephony server already accepted. Both speak the carrier
protocol through :class:`TelephonyProtocolMixin`.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import websockets
from websockets.asyncio.server import ServerConnection

from easycat._epoch import Epoch, Lease
from easycat._net import is_loopback_host
from easycat._numeric import is_finite_number
from easycat.events import EventBus
from easycat.runtime._event_tasks import RuntimeTaskScope
from easycat.runtime.scope import BackgroundTaskScope, RuntimeScope
from easycat.transports._base import AudioQueueMixin, ServerTransportBase
from easycat.transports._telephony_media import decode_telephony_raw, parse_telephony_message
from easycat.transports._telephony_protocol import TelephonyMediaConfig, TelephonyProtocolMixin

_TELEPHONY_RECEIVE_COHORT = "transport-receive"

logger = logging.getLogger(__name__)


def enforce_media_bind_auth(config: TelephonyMediaConfig, *, provider_label: str) -> None:
    """Reject a public media bind without a stream-token validator."""
    if (
        not is_loopback_host(config.host)
        and config.stream_token_validator is None
        and not config.unsafe_allow_no_auth
    ):
        raise ValueError(
            f"{type(config).__name__}.stream_token_validator is required when "
            f"binding {provider_label} media to a non-loopback host; pass "
            "unsafe_allow_no_auth=True only for an intentionally unauthenticated listener"
        )


class TelephonyListenerTransportBase(TelephonyProtocolMixin, ServerTransportBase):
    """Telephony media transport that hosts its own WebSocket listener."""

    def __init__(self, config: TelephonyMediaConfig, event_bus: EventBus | None) -> None:
        super().__init__(
            host=config.host,
            port=config.port,
            max_pending_chunks=config.max_pending_chunks,
            max_pending_bytes=config.max_pending_bytes,
        )
        self._init_protocol(config, event_bus)

    async def connect(self) -> None:
        """Start the media listener after enforcing a safe public bind."""
        enforce_media_bind_auth(self._config, provider_label=self._PROVIDER_LABEL)
        await super().connect()

    async def disconnect(self) -> None:
        """Disconnect the carrier and stop the server."""
        await super().disconnect()
        await self._expire_pending_marks()
        self._reset_call_state()

    async def _handle_connection(self, ws: ServerConnection) -> None:
        if self._ws is not None:
            logger.warning("Rejecting additional %s connection", self._PROVIDER_LABEL)
            await ws.close(4000, "Only one stream at a time")
            return

        self._ws = ws
        self._client_connected.set()
        logger.info("%s media stream connected", self._PROVIDER_LABEL)
        await self._receive_messages(ws)

    def _current_ws(self) -> ServerConnection | None:
        return self._ws

    def _reset_connection_state(self) -> None:
        self._ws = None

    async def _release_closed_peer(self, ws: ServerConnection) -> None:
        # Emit the dead call's ``CallEnded`` BEFORE releasing the slot: once
        # ``self._ws`` is cleared a replacement connection can claim it, and
        # the old receive handler's reconnect-race-guarded finally
        # (``_finalize_after_receive``) then skips its emit — a later ``start``
        # would overwrite the old call ids and observers would never see the
        # previous call end. The once-only flag makes the finally's emit a
        # no-op afterwards.
        await self._emit_claimed_call_ended(self._claim_call_ended())
        # Re-checked after the emit: it awaits real subscribers, so a
        # reconnect can claim the slot during that suspension and this clear
        # would otherwise destroy the replacement's state (gh 1103).
        if self._owns_connection(ws):
            self._ws = None
            self._client_connected.clear()
            self._forget_stream()


class TelephonyConnectionTransportBase(TelephonyProtocolMixin, AudioQueueMixin):
    """Accepted-socket telephony media transport: one shared lifecycle machine.

    Wraps exactly one injected WebSocket connection and owns everything that
    is identical across carriers: single-flight :meth:`connect` transactions
    with startup rollback, serialized disconnect with an interrupted-cleanup
    retry ledger, receive-task reaping that never consumes caller
    cancellation, reconnect-race-guarded cleanup, and ``wait_for_start``
    preflight so invalid media sockets never compile provider configuration.
    """

    def __init__(
        self,
        ws: ServerConnection,
        config: TelephonyMediaConfig,
        event_bus: EventBus | None,
    ) -> None:
        lower = self._PROVIDER_LABEL.lower()
        self._ws = ws
        # AudioQueueMixin preserves a constructor-injected event bus while it
        # initializes the queue and diagnostics machinery.
        self._event_bus = event_bus
        self._receive_task: asyncio.Task[None] | None = None
        self._receive_tasks = RuntimeTaskScope(
            owner_label=f"{lower}-connection-receive",
            member_name=f"{lower}_receive",
            cohort=_TELEPHONY_RECEIVE_COHORT,
            logger=logger,
            failure_message=f"{self._PROVIDER_LABEL} receive loop failed",
            drop_if_closed=False,
        )
        self._pending_start_message: dict[str, Any] | None = None
        self._pending_start_claims: dict[str, str] | None = None
        self._connection_epoch: Epoch[ServerConnection | None] = Epoch(None)
        # One accepted WebSocket supports one connection lifecycle. A shared
        # task makes concurrent connect() callers observe the same tentative
        # start/observer outcome instead of treating `_connected=True` as a
        # completed handshake.
        self._connect_task: asyncio.Task[None] | None = None
        self._lifecycle_tasks = BackgroundTaskScope(name=f"{lower}-connection-lifecycle")
        self._socket_consumed = False
        # The accepted socket remains cleanup-owned until close succeeds.
        # Public connected state and receive metadata may already be cleared
        # when cancellation/failure interrupts disconnect, so keep an explicit
        # retry ledger instead of relying on those fields for admission.
        self._socket_close_pending = True
        self._disconnect_cleanup_error: Exception | None = None
        # Serialize socket ownership transitions. ``connect`` releases this
        # lock while dispatching a deferred CallAnswered event so an observer
        # can still initiate disconnect; its final publish phase reacquires the
        # lock and rejects a generation invalidated by that disconnect.
        self._lifecycle_lock = asyncio.Lock()
        self._lifecycle_owner: asyncio.Task[Any] | None = None
        self._lifecycle_action: str | None = None
        self._init_audio_queue(config.max_pending_chunks, config.max_pending_bytes)
        self._init_protocol(config, event_bus)

    def _current_ws(self) -> ServerConnection | None:
        return self._ws

    def _reset_connection_state(self) -> None:
        self._connected = False
        if self._connection_epoch.capture().value is self._ws:
            self._connection_epoch.bump(None)

    async def _release_closed_peer(self, ws: ServerConnection) -> None:
        self._connected = False
        self._client_connected.clear()
        self._forget_stream()

    def _has_active_call_state(self) -> bool:
        """Return True while any per-call teardown state remains."""
        return (
            self._active_stream() is not None
            or self._active_call() is not None
            or self._call_identity is not None
            or self._answered_at is not None
            or self._call_ended_emitted
        )

    # ── Shared runtime-scope plumbing ─────────────────────────────

    def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach receive and event work to the owning transport scope."""
        super().set_runtime_scope(parent, name=name)
        scope = self._emit_scope
        assert scope is not None
        self._receive_tasks.bind(scope)

    # ── Connect transaction ───────────────────────────────────────

    async def connect(self) -> None:
        current = asyncio.current_task()
        if current is not None and self._connect_task is current:
            return
        if current is not None and self._lifecycle_owner is current:
            raise RuntimeError(f"{type(self).__name__}.connect() cannot run during disconnect()")
        leader = False
        connect_task: asyncio.Task[None] | None = None
        async with self._lifecycle_lock:
            connect_task = self._connect_task
            leader = connect_task is None or connect_task.done()
            if leader:
                connect_task = self._lifecycle_tasks.create_task(
                    f"{self._PROVIDER_LABEL.lower()}-connection-connect",
                    self._connect_transaction(),
                    log_errors=False,
                )
                self._connect_task = connect_task
        if connect_task is None:
            raise RuntimeError(
                f"{self._PROVIDER_LABEL} connection transaction was not initialized"
            )
        if leader:
            # Cancellation of the initiating caller cancels the shared
            # transaction so partial startup rolls back just as it did before
            # connect became single-flight.
            await connect_task
        else:
            # A secondary caller may abandon its wait without cancelling the
            # connection transaction owned by the initiating caller.
            await asyncio.shield(connect_task)

    async def _connect_transaction(self) -> None:
        """Run one shared connection attempt with serialized publish phases."""
        current = asyncio.current_task()
        async with self._lifecycle_lock:
            self._lifecycle_owner = current
            self._lifecycle_action = "connect"
            try:
                connect_state = self._begin_connect_unlocked()
            finally:
                self._lifecycle_owner = None
                self._lifecycle_action = None
        if connect_state is None:
            return
        connection, pending_start, pending_claims = connect_state
        accepted = True
        try:
            # Event handlers run outside the lifecycle lock. In particular, a
            # CallAnswered observer may synchronously await disconnect().
            if pending_start is not None:
                accepted = await self._accept_start(
                    pending_start,
                    token_prevalidated=True,
                    prevalidated_claims=pending_claims,
                )
            async with self._lifecycle_lock:
                self._lifecycle_owner = current
                self._lifecycle_action = "connect"
                try:
                    if not accepted:
                        await self._rollback_connect_unlocked(connection)
                        return
                    if (
                        not connection.guard()
                        or connection.value is not self._ws
                        or not self._connected
                    ):
                        # A disconnect may have completed while an observer was
                        # running. Remove metadata published by that stale
                        # observer before reporting the invalidated connect.
                        self._clear_connection_metadata()
                        self._enqueue_sentinel()
                        raise ConnectionError(
                            f"{self._PROVIDER_LABEL} transport disconnected during connect"
                        )
                    receive_task = self._receive_tasks.create_task(
                        self._receive_messages(self._ws),
                        task_name=f"{self._PROVIDER_LABEL.lower()}-connection-receive",
                    )
                    assert receive_task is not None
                    self._receive_task = receive_task
                finally:
                    self._lifecycle_owner = None
                    self._lifecycle_action = None
        except BaseException:
            await self._rollback_connect(connection)
            raise

    def _begin_connect_unlocked(
        self,
    ) -> (
        tuple[
            Lease[ServerConnection | None],
            dict[str, Any] | None,
            dict[str, str] | None,
        ]
        | None
    ):
        """Claim the accepted socket while holding ``_lifecycle_lock``."""
        label = self._PROVIDER_LABEL
        if self._connected:
            return None
        if self._disconnect_cleanup_error is not None:
            raise RuntimeError(
                f"{label} connection cleanup is incomplete; call disconnect() "
                "again before reconnecting"
            ) from self._disconnect_cleanup_error
        if self._socket_consumed:
            if self._socket_close_pending:
                raise RuntimeError(
                    f"{label} accepted connection has ended; call disconnect() "
                    "to finish socket cleanup"
                )
            raise RuntimeError(f"{label} accepted connection is already closed")
        if not self._socket_close_pending:
            raise RuntimeError(f"{label} accepted connection is already closed")
        self._socket_consumed = True
        self._connection_epoch.bump(self._ws)
        connection = self._connection_epoch.capture()
        self._connected = True
        self._socket_close_pending = True
        self._reset_audio_queue()
        self._client_connected.set()
        pending_start = self._pending_start_message
        pending_claims = self._pending_start_claims
        self._pending_start_message = None
        self._pending_start_claims = None
        return connection, pending_start, pending_claims

    async def _rollback_connect(self, connection: Lease[ServerConnection | None]) -> None:
        """Serialize rollback with a competing disconnect."""
        current = asyncio.current_task()
        async with self._lifecycle_lock:
            self._lifecycle_owner = current
            self._lifecycle_action = "connect"
            try:
                await self._rollback_connect_unlocked(connection)
            finally:
                self._lifecycle_owner = None
                self._lifecycle_action = None

    async def _rollback_connect_unlocked(
        self,
        connection: Lease[ServerConnection | None],
    ) -> None:
        """Roll back one connection lease while holding ``_lifecycle_lock``."""
        if not connection.guard():
            return
        self._connection_epoch.bump(None)
        self._connected = False
        self._client_connected.clear()
        self._receive_task = None
        self._clear_connection_metadata()
        self._enqueue_sentinel()
        try:
            await self._close_socket_for_disconnect()
        except asyncio.CancelledError:
            self._publish_interrupted_disconnect()
            raise
        except Exception as exc:
            self._disconnect_cleanup_error = exc
            logger.debug(
                "Error closing %s WebSocket after connect failure",
                self._PROVIDER_LABEL,
                exc_info=True,
            )
        await self._drain_emit_tasks()

    # ── Disconnect ────────────────────────────────────────────────

    async def disconnect(self) -> None:
        current = asyncio.current_task()
        if current is not None and self._lifecycle_owner is current:
            if self._lifecycle_action == "disconnect":
                return
            raise RuntimeError(f"{type(self).__name__}.disconnect() cannot run during connect()")
        async with self._lifecycle_lock:
            self._lifecycle_owner = current
            self._lifecycle_action = "disconnect"
            try:
                try:
                    await self._disconnect_unlocked()
                except asyncio.CancelledError:
                    self._publish_interrupted_disconnect()
                    raise
            finally:
                self._lifecycle_owner = None
                self._lifecycle_action = None

    async def _disconnect_unlocked(self) -> None:
        """Disconnect while holding ``_lifecycle_lock``."""
        # Remote EOF clears ``_connected`` in the shared receive finalizer
        # before the owner calls disconnect. Only skip once the connection
        # task and all per-call teardown state have been released.
        if (
            not self._connected
            and self._receive_task is None
            and not self._has_active_call_state()
            and self._pending_start_message is None
            and not self._emit_tasks
            and not self._socket_close_pending
            and self._disconnect_cleanup_error is None
        ):
            return
        self._connection_epoch.bump(None)
        self._connected = False
        self._client_connected.clear()
        receive_task = self._receive_task
        self._receive_task = None
        cleanup_errors: list[Exception] = []
        await self._reap_receive_task_for_disconnect(receive_task)
        self._clear_connection_metadata()
        if self._socket_close_pending:
            try:
                await self._close_socket_for_disconnect()
            except Exception as exc:
                logger.debug("Error closing %s WebSocket", self._PROVIDER_LABEL, exc_info=True)
                cleanup_errors.append(exc)
        self._enqueue_sentinel()
        try:
            await self._drain_emit_tasks()
        except Exception as exc:
            logger.debug(
                "Error draining %s diagnostic events", self._PROVIDER_LABEL, exc_info=True
            )
            cleanup_errors.append(exc)
        self._disconnect_cleanup_error = cleanup_errors[0] if cleanup_errors else None
        if cleanup_errors:
            raise cleanup_errors[0]

    async def _reap_receive_task_for_disconnect(
        self,
        receive_task: asyncio.Task[None] | None,
    ) -> None:
        """Cancel the receive loop without consuming caller cancellation."""
        if receive_task is None or receive_task is asyncio.current_task():
            return
        current = asyncio.current_task()
        cancellation_count = current.cancelling() if current is not None else 0
        if not receive_task.done():
            receive_task.cancel()
        try:
            await receive_task
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancellation_count:
                raise
        except Exception:
            logger.debug(
                "%s receive loop failed during disconnect",
                self._PROVIDER_LABEL,
                exc_info=True,
            )
        if current is not None and current.cancelling() > cancellation_count:
            raise asyncio.CancelledError

    async def _close_socket_for_disconnect(self) -> None:
        """Close the accepted socket and clear its retry ledger on success."""
        await self._ws.close()
        self._socket_close_pending = False

    def _publish_interrupted_disconnect(self) -> None:
        """Preserve caller cancellation while retaining unfinished cleanup."""
        self._connected = False
        self._client_connected.clear()
        self._clear_connection_metadata()
        self._enqueue_sentinel()
        self._disconnect_cleanup_error = RuntimeError(
            f"{self._PROVIDER_LABEL} connection disconnect was interrupted by cancellation"
        )

    def _clear_connection_metadata(self) -> None:
        """Reset every per-call field, including staged pre-connect state."""
        self._reset_call_state()
        self._pending_start_message = None
        self._pending_start_claims = None

    # ── Pre-start preflight ───────────────────────────────────────

    async def _handle_pre_start_message(self, msg: dict[str, Any]) -> bool | None:
        """Route a pre-connect message; ``start`` staging decides the verdict."""
        event = msg.get("event")
        if event == "start":
            return await self._store_prevalidated_start(msg)

        handler = self._MESSAGE_HANDLERS.get(event) if isinstance(event, str) else None
        if handler is None:
            logger.debug("Unknown %s event: %s", self._PROVIDER_LABEL, event)
            return None
        await handler(self, msg)
        return None

    async def _store_prevalidated_start(self, msg: dict[str, Any]) -> bool | None:
        """Validate and stage a start frame seen before ``connect()``."""
        start = self._start_payload(msg)
        if start is None:
            return None
        stream_id = await self._validated_stream_id(msg, start)
        if stream_id is None:
            return False
        claims = await self._authorized_claims(start, stream_id)
        if claims is None:
            return False
        self._pending_start_message = msg
        self._pending_start_claims = claims
        return True

    async def wait_for_start(self, *, timeout_s: float | None = None) -> bool:
        """Read through the first authenticated ``start`` message.

        The multi-call telephony servers use this before creating an EasyCat
        session so invalid media sockets never compile provider configuration.
        The one-time token is consumed here; the accepted ``start`` frame is
        stored and applied during ``connect()`` after Session has attached the
        event bus and caller-identity sink.
        """
        if timeout_s is None:
            return await self._wait_for_start()
        if not is_finite_number(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        try:
            async with asyncio.timeout(timeout_s):
                return await self._wait_for_start()
        except TimeoutError:
            await self._ws.close(1008, f"Timed out waiting for {self._PROVIDER_LABEL} start")
            return False

    async def _wait_for_start(self) -> bool:
        if self._active_stream() is not None or self._pending_start_message is not None:
            return True
        if self._connected:
            return self._active_stream() is not None

        ws = self._ws
        try:
            async for raw in ws:
                decoded = decode_telephony_raw(raw, provider=self._PROVIDER_LABEL)
                if decoded is None:
                    continue
                msg = parse_telephony_message(decoded, provider=self._PROVIDER_LABEL)
                if msg is None:
                    continue
                result = await self._handle_pre_start_message(msg)
                if result is not None:
                    return result
        except websockets.exceptions.ConnectionClosed as exc:
            logger.info("%s media stream disconnected before start", self._PROVIDER_LABEL)
            if isinstance(exc, websockets.exceptions.ConnectionClosedError):
                reason = f"{self._PROVIDER_LABEL.lower()} stream closed abnormally before start"
                self._record_transport_disconnect(reason)
        return False
