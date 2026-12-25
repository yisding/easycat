"""A client WebSocket that connects again when it drops, for STT, TTS and transports."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, NoReturn

import websockets
from websockets.asyncio.client import ClientConnection

from easycat._internal.logging import WEBSOCKET_CLIENT_LOGGER
from easycat._internal.numeric import require_positive_number, require_probability
from easycat._internal.task_scope import BackgroundTaskScope

logger = logging.getLogger(__name__)

# Set only while ``on_reconnect`` runs: the callback must send the first frames of the
# protocol on the new socket, while every other sender still waits for it to finish.
_RECONNECT_CALLBACK_SOCKET: ContextVar[tuple[ReconnectingWebSocket, ClientConnection] | None] = (
    ContextVar(
        "reconnect_callback_socket",
        default=None,
    )
)

# Callback types for connection lifecycle hooks.
ReconnectCallback = Callable[[], Coroutine[Any, Any, None] | None]
DisconnectCallback = Callable[
    [websockets.exceptions.ConnectionClosed],
    Coroutine[Any, Any, None] | None,
]


@dataclass
class ReconnectConfig:
    """Configuration for reconnection behavior."""

    max_retries: int = 3  # 0 = no retries, -1 = unlimited
    base_delay: float = 1.0
    max_delay: float = 30.0
    backoff_factor: float = 2.0
    jitter_factor: float = 0.5  # 0.0 = no jitter, 1.0 = full jitter
    extra_headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int):
            raise ValueError("max_retries must be an integer")  # noqa: TRY004 domain-specific validation error
        if self.max_retries < -1:
            raise ValueError("max_retries must be -1 for unlimited retries or >= 0")

        require_positive_number("base_delay", self.base_delay)
        require_positive_number("max_delay", self.max_delay)
        if self.max_delay < self.base_delay:
            raise ValueError("max_delay must be greater than or equal to base_delay")

        require_positive_number("backoff_factor", self.backoff_factor)
        if self.backoff_factor < 1.0:
            raise ValueError("backoff_factor must be >= 1.0")

        require_probability("jitter_factor", self.jitter_factor)


def _connect(url: str, *, additional_headers: Any) -> websockets.connect:
    return websockets.connect(
        url, additional_headers=additional_headers, logger=WEBSOCKET_CLIENT_LOGGER
    )


def close_code(exc: BaseException | None) -> int | None:
    """Return the code that the server closed with, from *exc* or from what caused it."""
    while exc is not None:
        if isinstance(exc, websockets.exceptions.ConnectionClosed) and exc.rcvd is not None:
            return exc.rcvd.code
        exc = exc.__cause__
    return None


async def connect_until_stopped(  # noqa: C901 - race cleanup preserves exception precedence
    ws: ReconnectingWebSocket,
    stop_event: asyncio.Event,
) -> bool:
    """Connect, or give up when *stop_event* fires first. Return whether it connected.

    With ``max_retries=-1``, ``connect`` alone goes on forever while the server is down, and
    Ctrl-C would wait for it. The socket is closed when this returns False.
    """

    async def capture_connect() -> BaseException | None:
        try:
            await ws.connect()
        except BaseException as exc:  # noqa: BLE001 - returned after child settlement
            return exc
        return None

    wait_error: BaseException | None = None
    stop_won = False
    stop_close_error: BaseException | None = None
    async with asyncio.TaskGroup() as race:
        connect_task = race.create_task(
            capture_connect(),
            name="websocket_connect_until_stopped",
        )
        stop_task = race.create_task(
            stop_event.wait(),
            name="websocket_connect_stop_wait",
        )
        try:
            done, _ = await asyncio.wait(
                {connect_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except BaseException as exc:  # noqa: BLE001 - cleanup then re-raise primary
            wait_error = exc
            connect_task.cancel()
            try:
                await ws.close()
            except BaseException as close_error:  # noqa: BLE001 cleanup note on primary
                wait_error.add_note(
                    f"WebSocket cleanup after interrupted connect failed: {close_error!r}"
                )
        else:
            stop_won = connect_task not in done
            if stop_won:
                connect_task.cancel()
                try:
                    await ws.close()
                except BaseException as close_error:  # noqa: BLE001 - re-raised after settle
                    stop_close_error = close_error
        finally:
            if not stop_task.done():
                stop_task.cancel()

    if wait_error is not None:
        raise wait_error
    if stop_close_error is not None:
        raise stop_close_error
    if stop_won:
        return False
    connect_error = connect_task.result()
    if connect_error is not None:
        raise connect_error
    return True


class ReconnectingWebSocket:
    """A WebSocket client that connects again when the connection drops.

    Attempts wait longer each time, with some randomness. *on_reconnect* prepares a new
    connection for the protocol of the provider before anything else is sent on it. The event
    bus gets ``ReconnectAttempt``, ``ReconnectSuccess`` and ``ReconnectFailure``.
    """

    def __init__(
        self,
        url: str,
        config: ReconnectConfig | None = None,
        event_bus: Any | None = None,
        provider_name: str = "websocket",
        connect_fn: Callable[..., Coroutine[Any, Any, ClientConnection]] | None = None,
        on_reconnect: ReconnectCallback | None = None,
        on_give_up: ReconnectCallback | None = None,
        on_disconnect: DisconnectCallback | None = None,
    ) -> None:
        self._url = url
        self._config = config or ReconnectConfig()
        self._event_bus = event_bus
        self._provider_name = provider_name
        self._connect_fn = connect_fn
        self._on_reconnect = on_reconnect
        self._on_give_up = on_give_up
        self._on_disconnect = on_disconnect
        self._ws: ClientConnection | None = None
        # Connections that still need a successful close.
        self._pending_connection_closes: list[ClientConnection] = []
        self._connection_cleanup_lock = asyncio.Lock()
        self._background_tasks = BackgroundTaskScope(name="reconnecting-websocket")
        self._background_task_sequence = 0
        self._closed = False
        # The connection was lost for good, and nobody asked for that. A provider then reports
        # an error, and not an empty transcript.
        self._died_abnormally = False
        #: How the last connection was lost, with the code and reason of the server.
        self.last_drop: websockets.exceptions.ConnectionClosed | None = None
        self._last_connect_attempts = 0
        self._reconnect_attempts_exhausted: int | None = None
        self._reconnect_exhaustion_reason: str | None = None
        self._connect_lock = asyncio.Lock()
        self._close_event = asyncio.Event()
        # Cleared while ``recv_iter`` connects again, so that a send waits for the new socket.
        self._connected = asyncio.Event()
        # The socket that ``on_reconnect`` may use right now. A task that the callback started
        # keeps the ContextVar, and must not get past the others when the callback is over.
        self._reconnect_callback_candidate: ClientConnection | None = None
        self._ever_connected = False
        self._expecting_peer_close = False
        # How long a send waits for a reconnect. A slower one fails the send, because the call
        # cannot stand still for all the retries.
        self._send_wait_timeout = min(self._config.max_delay, max(self._config.base_delay, 5.0))

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._ws.close_code is None

    def expect_peer_close(self) -> None:
        """Treat the peer's next close as the end of the stream, not a drop to reconnect from.

        Call it before a command that makes the server hang up (Deepgram ``CloseStream``,
        Cartesia ``close``). An abnormal close is still recorded. The next successful connect
        clears this.
        """
        self._expecting_peer_close = True

    @property
    def died_abnormally(self) -> bool:
        return self._died_abnormally

    @property
    def reconnect_attempts_exhausted(self) -> int | None:
        return self._reconnect_attempts_exhausted

    @property
    def reconnect_exhaustion_reason(self) -> str | None:
        return self._reconnect_exhaustion_reason

    async def connect(self) -> None:
        """Establish the WebSocket connection."""
        async with self._connect_lock:
            if self._closed:
                raise RuntimeError("WebSocket has been closed")
            if self.is_connected:
                return
            await self._connect_with_retry()

    def _compute_delay(self, base_delay: float) -> float:
        """Spread *base_delay* randomly to both sides, and keep it below ``max_delay``."""
        jitter = self._config.jitter_factor
        if jitter <= 0:
            return base_delay
        jittered = base_delay * (1.0 - jitter + random.random() * 2.0 * jitter)
        return min(jittered, self._config.max_delay)

    def _max_attempts(self) -> int | None:
        """How often to try to connect, or None for no limit."""
        if self._config.max_retries < 0:
            return None  # unlimited
        return self._config.max_retries + 1

    async def _connect_with_retry(self, *, notify_reconnect: bool = False) -> None:
        await self._retry_pending_connection_closes()
        delay = self._config.base_delay
        last_error: Exception | None = None
        max_attempts = self._max_attempts()
        attempt = 0

        while True:
            if self._closed:
                raise ConnectionError("WebSocket closed during reconnect")
            try:
                await self._emit_reconnect_attempt(attempt + 1)
                connect_fn = self._connect_fn or _connect
                candidate = await self._connect_attempt_or_close(
                    connect_fn(
                        self._url,
                        additional_headers=self._config.extra_headers,
                    )
                )
            except Exception as exc:
                if self._closed:
                    raise ConnectionError("WebSocket closed during reconnect") from exc
                last_error = exc
                attempt += 1
                if max_attempts is not None and attempt >= max_attempts:
                    break
                jittered_delay = self._compute_delay(delay)
                logger.warning(
                    "WebSocket connection attempt %d failed: %s. Retrying in %.1fs",
                    attempt,
                    exc,
                    jittered_delay,
                )
                await self._backoff_or_close(jittered_delay)
                delay = min(delay * self._config.backoff_factor, self._config.max_delay)
                continue

            # Outside the ``try``: a callback that fails is no reason to connect again.
            await self._install_connection(candidate, attempt, notify_reconnect)
            return

        self._last_connect_attempts = attempt
        if notify_reconnect:
            self._mark_reconnect_exhausted(attempt, "failed reconnect attempts")
        await self._emit_reconnect_failure(str(last_error))
        if self._on_give_up:
            await self._invoke_callback(self._on_give_up, suppress_errors=True)
        raise ConnectionError(f"Failed to connect after {attempt} attempts") from last_error

    async def _install_connection(
        self,
        candidate: ClientConnection,
        attempt: int,
        notify_reconnect: bool,
    ) -> None:
        if self._closed:
            self._retain_connection_for_close(candidate)
            try:
                await self._close_retained_connection(candidate)
            except BaseException as cleanup_error:
                raise ConnectionError("WebSocket closed during reconnect") from cleanup_error
            raise ConnectionError("WebSocket closed during reconnect")
        previous_ws = self._ws
        was_connected = self._connected.is_set()
        previous_state = (
            self._ever_connected,
            self._died_abnormally,
            self._last_connect_attempts,
            self._reconnect_attempts_exhausted,
            self._reconnect_exhaustion_reason,
        )
        self._ws = candidate
        logger.debug(
            "WebSocket connected to %s (attempt %d)",
            self._url.partition("?")[0],  # The rest may hold a token.
            attempt + 1,
        )
        self._connected.clear()
        try:
            if (notify_reconnect or attempt > 0) and self._on_reconnect:
                self._reconnect_callback_candidate = candidate
                callback_token = _RECONNECT_CALLBACK_SOCKET.set((self, candidate))
                try:
                    await self._invoke_callback(self._on_reconnect)
                finally:
                    _RECONNECT_CALLBACK_SOCKET.reset(callback_token)
                    if self._reconnect_callback_candidate is candidate:
                        self._reconnect_callback_candidate = None
            # Not earlier: audio must not reach the server before the configuration does.
            self._connected.set()
            await self._emit_reconnect_success()
            if self._closed:
                raise ConnectionError("WebSocket closed during reconnect")
        except BaseException as install_error:
            if not self._closed and self._ws is candidate:
                self._ws = previous_ws
                if was_connected:
                    self._connected.set()
                else:
                    self._connected.clear()
                (
                    self._ever_connected,
                    self._died_abnormally,
                    self._last_connect_attempts,
                    self._reconnect_attempts_exhausted,
                    self._reconnect_exhaustion_reason,
                ) = previous_state
            else:
                self._connected.clear()
            self._retain_connection_for_close(candidate)
            try:
                await self._close_retained_connection(candidate)
            except BaseException as close_error:  # noqa: BLE001 intentional boundary or best-effort cleanup
                install_error.add_note(f"candidate rollback close failed: {close_error!r}")
            raise

        self._ever_connected = True
        self._died_abnormally = False
        self._last_connect_attempts = 0
        self._reconnect_attempts_exhausted = None
        self._reconnect_exhaustion_reason = None
        self._expecting_peer_close = False

    def _retain_connection_for_close(self, connection: ClientConnection) -> None:
        """Record cleanup ownership once, comparing connections by identity."""
        if not any(owned is connection for owned in self._pending_connection_closes):
            self._pending_connection_closes.append(connection)

    def _release_connection_after_close(self, connection: ClientConnection) -> None:
        for index, owned in enumerate(self._pending_connection_closes):
            if owned is connection:
                del self._pending_connection_closes[index]
                break

    async def _close_retained_connection(self, connection: ClientConnection) -> None:
        """Close *connection*, and forget it only when that worked."""
        async with self._connection_cleanup_lock:
            if not any(owned is connection for owned in self._pending_connection_closes):
                return
            await connection.close()
            self._release_connection_after_close(connection)

    async def _retry_pending_connection_closes(self) -> None:
        """Close what is still open from before."""
        while self._pending_connection_closes:
            connection = self._pending_connection_closes[0]
            caller = asyncio.current_task()
            cancellation_requests = caller.cancelling() if caller is not None else 0
            try:
                await self._close_retained_connection(connection)
            except asyncio.CancelledError as close_error:
                if caller is not None and caller.cancelling() > cancellation_requests:
                    raise
                raise RuntimeError(
                    "Previous WebSocket connection cleanup is incomplete; "
                    "retry close() or connect() after cleanup recovers"
                ) from close_error
            except BaseException as close_error:
                raise RuntimeError(
                    "Previous WebSocket connection cleanup is incomplete; "
                    "retry close() or connect() after cleanup recovers"
                ) from close_error

    async def _connect_attempt_or_close(
        self,
        operation: Awaitable[ClientConnection],
    ) -> ClientConnection:
        """Wait for one attempt to connect, or raise as soon as ``close`` is called."""

        async def await_connection() -> ClientConnection:
            return await operation

        connect_task = self._background_tasks.create_task(
            self._next_background_task_name("websocket_connection_attempt"),
            await_connection(),
            log_errors=False,
        )
        close_task = self._background_tasks.create_task(
            self._next_background_task_name("websocket_connection_close_wait"),
            self._close_event.wait(),
            log_errors=False,
        )
        try:
            done, _ = await asyncio.wait(
                {connect_task, close_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if connect_task in done:
                return connect_task.result()
            connect_task.cancel()
            raise ConnectionError("WebSocket closed during reconnect")
        except BaseException:
            if not connect_task.done():
                connect_task.cancel()
                connect_task.add_done_callback(self._close_late_connection)
            raise
        finally:
            close_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await close_task

    async def _backoff_or_close(self, delay: float) -> None:
        close_won = False
        async with asyncio.TaskGroup() as race:
            sleep_task = race.create_task(
                asyncio.sleep(delay),
                name="websocket_reconnect_backoff",
            )
            close_task = race.create_task(
                self._close_event.wait(),
                name="websocket_reconnect_close_wait",
            )
            try:
                done, _ = await asyncio.wait(
                    {sleep_task, close_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                close_won = close_task in done
            finally:
                for task in (sleep_task, close_task):
                    if not task.done():
                        task.cancel()
        if close_won:
            raise ConnectionError("WebSocket closed during reconnect")

    def _close_late_connection(self, task: asyncio.Future[ClientConnection]) -> None:
        """Close a connection that came after everybody had stopped waiting for it."""
        if task.cancelled():
            return
        try:
            connection = task.result()
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return
        self._retain_connection_for_close(connection)
        self._background_tasks.create_task(
            self._next_background_task_name("websocket_late_connection_cleanup"),
            self._close_late_retained_connection(connection),
        )

    def _next_background_task_name(self, prefix: str) -> str:
        self._background_task_sequence += 1
        return f"{prefix}:{self._background_task_sequence}"

    async def _close_late_retained_connection(self, connection: ClientConnection) -> None:
        try:
            await self._close_retained_connection(connection)
        except BaseException:
            logger.debug("Error closing late WebSocket connection", exc_info=True)
            raise

    def _mark_reconnect_exhausted(self, attempts: int, reason: str) -> None:
        self._died_abnormally = True
        self._reconnect_attempts_exhausted = attempts
        self._reconnect_exhaustion_reason = reason

    def _reconnect_callback_connection(self) -> ClientConnection | None:
        """The new socket, for the ``on_reconnect`` callback that prepares it. None for others."""
        callback = _RECONNECT_CALLBACK_SOCKET.get()
        if callback is not None:
            owner, candidate = callback
            if (
                owner is self
                and self._reconnect_callback_candidate is candidate
                and self._ws is candidate
            ):
                return candidate
        return None

    async def _wait_until_connected(self) -> None:
        if self._connected.is_set():
            return
        # Wait only where a reconnect is on its way.
        if not self._ever_connected:
            raise RuntimeError("WebSocket is not connected")
        if self._ws is None and not self._connect_lock.locked():
            if self._closed:
                raise RuntimeError("WebSocket has been closed")
            raise RuntimeError("WebSocket is not connected")
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=self._send_wait_timeout)
        except TimeoutError as exc:
            raise RuntimeError("WebSocket is not connected") from exc

    async def _await_connected(self) -> ClientConnection:
        """Return the live socket. While a reconnect is on its way, wait for the new one."""
        if self._closed:
            raise RuntimeError("WebSocket has been closed")
        callback_ws = self._reconnect_callback_connection()
        if callback_ws is not None:
            return callback_ws
        await self._wait_until_connected()
        # ``close`` wakes the senders too.
        if self._closed:
            raise RuntimeError("WebSocket has been closed")
        ws = self._ws
        if ws is None:
            if self._closed:
                raise RuntimeError("WebSocket has been closed")
            raise RuntimeError("WebSocket is not connected")
        return ws

    async def send(self, message: str | bytes) -> None:
        """Send a message. While a reconnect is on its way, wait for the new socket."""
        ws = await self._await_connected()
        await ws.send(message)

    async def send_prepared(
        self,
        prepare: Callable[[], str | bytes | None],
    ) -> bool:
        """Send what *prepare* returns, and return False when that is None.

        *prepare* runs only when the socket is ready. An encoder that has state makes its next
        frame there, after ``on_reconnect`` has reset it.
        """
        callback_ws = self._reconnect_callback_connection()
        if callback_ws is not None:
            message = prepare()
            if message is None:
                return False
            await callback_ws.send(message)
            return True

        while True:
            await self._wait_until_connected()
            async with self._connect_lock:
                # The connection dropped while this sender waited for the lock. Give the
                # lock to the reconnect.
                if not self._connected.is_set():
                    continue
                if self._closed:
                    raise RuntimeError("WebSocket has been closed")
                ws = self._ws
                if ws is None:
                    raise RuntimeError("WebSocket is not connected")
                message = prepare()
                if message is None:
                    return False
                await ws.send(message)
                return True

    async def recv(self) -> str | bytes:
        """Receive a message from the WebSocket."""
        ws = await self._await_connected()
        return await ws.recv()

    async def recv_iter(self) -> AsyncIterator[str | bytes]:
        """Yield the messages, also across dropped connections.

        With an ``on_reconnect`` hook, a drop connects again as ``connect`` does, and the messages
        go on. When that fails, the iterator ends, and ``died_abnormally`` is True. Without the
        hook, the ``ConnectionClosed`` is raised, because a protocol with a first message cannot go
        on by itself. After ``close`` the iterator just ends.
        """
        if self._ws is None:
            if self._closed:
                return
            raise RuntimeError("WebSocket is not connected")

        # Also a limit for reconnects that succeed: a server that accepts and drops at once
        # would otherwise keep this loop busy forever.
        remaining_reconnects = self._config.max_retries

        while True:
            try:
                async for message in self._ws:
                    yield message
                if self._closed or getattr(self._ws, "close_code", None) is None:
                    return
                raise self._normal_close_exception(self._ws)
            except websockets.exceptions.ConnectionClosed as exc:
                if not await self._recover_recv_iter_drop(exc, remaining_reconnects):
                    return
                if remaining_reconnects > 0:
                    remaining_reconnects -= 1

    async def _recover_recv_iter_drop(
        self,
        exc: websockets.exceptions.ConnectionClosed,
        remaining_reconnects: int,
    ) -> bool:
        """Return True when ``recv_iter`` can go on with a new connection."""
        self._connected.clear()
        if self._closed:
            return False
        self.last_drop = exc
        # Before ``on_disconnect``, which reports a provider that is lost during a call.
        if self._expecting_peer_close:
            return self._finish_expected_peer_close(exc)

        if self._on_disconnect is not None:
            await self._invoke_disconnect_callback(self._on_disconnect, exc)
            if self._closed:
                return False

        code = close_code(exc)
        if self._on_reconnect is None:
            self._propagate_unrecoverable_drop(exc, code)
        if remaining_reconnects == 0:
            logger.error(
                "WebSocket connection lost (code=%s). Reconnect budget exhausted; "
                "ending recv_iter",
                code,
            )
            self._mark_reconnect_exhausted(
                max(self._config.max_retries, 0),
                "successful reconnect cycle budget",
            )
            self._ws = None
            return False

        logger.warning(
            "WebSocket connection lost (code=%s). Attempting reconnect…",
            code,
        )
        try:
            async with self._connect_lock:
                await self._connect_with_retry(notify_reconnect=True)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            if self._closed:
                return False
            logger.error("Reconnection failed; ending recv_iter")
            if not self._died_abnormally:
                self._mark_reconnect_exhausted(
                    self._last_connect_attempts,
                    "failed reconnect attempts",
                )
            self._ws = None  # Later sends fail at once, instead of waiting for a reconnect.
            return False
        return True

    def _finish_expected_peer_close(
        self,
        exc: websockets.exceptions.ConnectionClosed,
    ) -> bool:
        """End ``recv_iter``. An abnormal close is recorded, but no reconnect could help."""
        if not isinstance(exc, websockets.exceptions.ConnectionClosedOK):
            self._mark_reconnect_exhausted(0, "peer closed abnormally during end-of-stream")
        self._ws = None
        return False

    def _propagate_unrecoverable_drop(
        self,
        exc: websockets.exceptions.ConnectionClosed,
        close_code: int | None,
    ) -> NoReturn:
        """Raise the drop, and record it unless the peer closed cleanly."""
        logger.warning(
            "WebSocket connection lost (code=%s). No on_reconnect callback "
            "configured; propagating ConnectionClosed for a clean restart.",
            close_code,
        )
        if not isinstance(exc, websockets.exceptions.ConnectionClosedOK):
            self._mark_reconnect_exhausted(0, "no on_reconnect callback")
        self._ws = None
        raise exc

    @staticmethod
    def _normal_close_exception(ws: ClientConnection) -> websockets.exceptions.ConnectionClosed:
        protocol_exc = getattr(getattr(ws, "protocol", None), "close_exc", None)
        if isinstance(protocol_exc, websockets.exceptions.ConnectionClosed):
            return protocol_exc
        code = getattr(ws, "close_code", None) or 1000
        reason = getattr(ws, "close_reason", None) or "connection closed"
        frame = websockets.frames.Close(code, reason)
        return websockets.exceptions.ConnectionClosedOK(frame, frame, True)

    async def close(self) -> None:
        """Close for good. An attempt to connect that is running stops at once."""
        self._closed = True
        self._close_event.set()
        # Wakes the senders that wait. They see the closed flag and raise.
        self._connected.set()
        ws, self._ws = self._ws, None
        if ws is not None:
            self._retain_connection_for_close(ws)
        self._connected.clear()
        await self._retry_pending_connection_closes()

    # ── Event emission helpers ────────────────────────────────────

    async def _emit_reconnect_attempt(self, attempt: int) -> None:
        if self._event_bus is not None:
            from easycat.events import ReconnectAttempt

            await self._event_bus.emit(
                ReconnectAttempt(provider=self._provider_name, attempt=attempt)
            )

    async def _emit_reconnect_success(self) -> None:
        if self._event_bus is not None:
            from easycat.events import ReconnectSuccess

            await self._event_bus.emit(ReconnectSuccess(provider=self._provider_name))

    async def _emit_reconnect_failure(self, error: str) -> None:
        if self._event_bus is not None:
            from easycat.events import ReconnectFailure

            await self._event_bus.emit(ReconnectFailure(provider=self._provider_name, error=error))

    async def _invoke_callback(
        self,
        callback: ReconnectCallback,
        *,
        suppress_errors: bool = False,
    ) -> None:
        """Invoke a sync or async callback."""
        try:
            result = callback()
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            logger.exception("Error in reconnect callback %s", callback)
            if not suppress_errors:
                raise

    async def _invoke_disconnect_callback(
        self,
        callback: DisconnectCallback,
        exc: websockets.exceptions.ConnectionClosed,
    ) -> None:
        """Invoke a sync or async disconnect observer."""
        try:
            result = callback(exc)
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            logger.exception("Error in disconnect callback %s", callback)
