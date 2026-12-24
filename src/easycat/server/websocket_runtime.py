"""Raw-WebSocket session server runtime: connection ownership, listener wait, and drain."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from easycat._internal.concurrency import (
    HardTimeoutStatus,
    OwnedTask,
    OwnedTaskMetadata,
    OwnerState,
    RuntimeSupervisor,
    SurvivorRegistry,
    hard_timeout,
    start_owned,
)
from easycat._internal.event_tasks import RuntimeTaskScope, wait_for_owned_future
from easycat.server.capacity import CapacityGate, _remaining_timeout
from easycat.server.session_manager import SessionStopReport, log_session_stop_failures

if TYPE_CHECKING:
    from easycat.session import Session


ConnectionT = TypeVar("ConnectionT")
SessionT = TypeVar("SessionT")
logger = logging.getLogger(__name__)

_WEBSOCKET_CLEANUP_TASK = "websocket_cleanup"
_WEBSOCKET_CLEANUP_COHORT = "websocket-cleanup"
_WEBSOCKET_CLOSE_TASK = "websocket_close"
_WEBSOCKET_CLOSE_COHORT = "websocket-close"


@dataclass(frozen=True, slots=True)
class _WebSocketCloseReport:
    failed_ids: frozenset[int] = frozenset()
    incomplete_ids: frozenset[int] = frozenset()

    @property
    def unsuccessful_ids(self) -> frozenset[int]:
        return self.failed_ids | self.incomplete_ids


def _start_websocket_close_tasks(
    connections: Iterable[object],
    *,
    task_scope: RuntimeTaskScope,
    code: int,
    reason: str,
) -> tuple[list[asyncio.Task[object]], dict[asyncio.Task[object], int], set[int]]:
    """Start or recover one owned close task per distinct connection."""
    close_tasks: list[asyncio.Task[object]] = []
    task_identities: dict[asyncio.Task[object], int] = {}
    failed_ids: set[int] = set()
    existing_tasks = {task.get_name(): task for task in task_scope.tasks()}
    seen: set[int] = set()
    for connection in connections:
        identity = id(connection)
        if identity in seen:
            continue
        seen.add(identity)
        close = getattr(connection, "close", None)
        if close is None:
            continue
        task_name = f"easycat-websocket-close-{identity}"
        existing = existing_tasks.get(task_name)
        if existing is not None:
            close_tasks.append(existing)
            task_identities[existing] = identity
            continue
        try:
            result = close(code=code, reason=reason)
        except Exception as exc:
            failed_ids.add(identity)
            logger.error(
                "WebSocket connection close %s failed",
                identity,
                exc_info=exc,
            )
            continue
        if isinstance(result, Awaitable):
            task = task_scope.create_task(
                _await_cleanup_result(result),
                task_name=task_name,
            )
            assert task is not None
            close_tasks.append(task)
            task_identities[task] = identity
    return close_tasks, task_identities, failed_ids


async def _settle_websocket_close_tasks(
    close_tasks: list[asyncio.Task[object]],
    task_identities: dict[asyncio.Task[object], int],
    failed_ids: set[int],
    *,
    timeout_s: float | None,
) -> _WebSocketCloseReport:
    """Wait for close tasks and classify failures versus incomplete cleanup."""
    if not close_tasks:
        return _WebSocketCloseReport(failed_ids=frozenset(failed_ids))
    done, pending = await asyncio.wait(
        close_tasks,
        timeout=None if timeout_s is None else max(timeout_s, 0.0),
    )
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.sleep(0)
        logger.warning(
            "WebSocket connections did not close within shutdown timeout; "
            "%s close task(s) remain unsuccessful",
            len(pending),
        )
        report_late = partial(
            _report_late_shutdown_task_result,
            "WebSocket connection close",
        )
        for task in pending:
            task.add_done_callback(report_late)
    for task in done:
        identity = task_identities[task]
        if task.cancelled():
            failed_ids.add(identity)
            logger.error(
                "WebSocket connection close task %s was cancelled",
                task.get_name(),
            )
            continue
        error = task.exception()
        if error is not None:
            failed_ids.add(identity)
            logger.error(
                "WebSocket connection close task %s failed",
                task.get_name(),
                exc_info=error,
            )
    return _WebSocketCloseReport(
        failed_ids=frozenset(failed_ids),
        incomplete_ids=frozenset(task_identities[task] for task in pending),
    )


async def close_websocket_connections(
    connections: Iterable[object],
    *,
    task_scope: RuntimeTaskScope,
    timeout_s: float | None,
    code: int = 1001,
    reason: str = "Server shutdown after drain",
) -> _WebSocketCloseReport:
    """Close surviving WebSocket connections after their session drain.

    ``websockets.Server.close(close_connections=False)`` stops accepting but
    intentionally leaves established connections open. Calling ``close()``
    again cannot switch that mode because the method is idempotent, so servers
    must retain the accepted connection objects and close survivors explicitly
    after the graceful session window.
    """
    close_tasks, task_identities, failed_ids = _start_websocket_close_tasks(
        connections,
        task_scope=task_scope,
        code=code,
        reason=reason,
    )
    return await _settle_websocket_close_tasks(
        close_tasks,
        task_identities,
        failed_ids,
        timeout_s=timeout_s,
    )


async def cancel_handler_tasks(
    tasks: Iterable[asyncio.Task[object]],
    *,
    timeout_s: float | None,
) -> None:
    """Cancel and reap connection handlers that survived transport shutdown."""
    current = asyncio.current_task()
    pending = [task for task in tasks if task is not current and not task.done()]
    for task in pending:
        task.cancel()
    if pending:
        done, unfinished = await asyncio.wait(
            pending,
            timeout=None if timeout_s is None else max(timeout_s, 0.0),
        )
        results: list[object | BaseException] = []
        done_tasks: list[asyncio.Task[object]] = []
        for task in done:
            done_tasks.append(task)
            if task.cancelled():
                results.append(asyncio.CancelledError())
            else:
                error = task.exception()
                results.append(error if error is not None else task.result())
        _report_shutdown_task_results(
            "WebSocket handler",
            done_tasks,
            results,
            explicitly_cancelled=set(pending),
        )
        if unfinished:
            logger.warning(
                "WebSocket handlers did not stop within shutdown timeout; "
                "%s handler task(s) remain active",
                len(unfinished),
            )
            report_late = partial(
                _report_late_shutdown_task_result,
                "WebSocket handler",
            )
            for task in unfinished:
                task.add_done_callback(report_late)


def _report_shutdown_task_results(
    stage: str,
    tasks: list[asyncio.Task[object]],
    results: list[object | BaseException],
    *,
    explicitly_cancelled: set[asyncio.Task[object]],
) -> int:
    """Log unexpected shutdown failures and return their count."""
    failures = 0
    for task, result in zip(tasks, results, strict=True):
        if not isinstance(result, BaseException):
            continue
        if isinstance(result, asyncio.CancelledError) and task in explicitly_cancelled:
            continue
        failures += 1
        logger.error(
            "%s task %s failed",
            stage,
            task.get_name(),
            exc_info=result,
        )
    return failures


def _report_late_shutdown_task_result(stage: str, task: asyncio.Task[object]) -> None:
    """Report a shutdown worker that fails after its hard deadline."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "%s task %s failed",
            stage,
            task.get_name(),
            exc_info=error,
        )


class WebSocketSessionRuntime(Generic[ConnectionT, SessionT]):
    """Own one raw-WebSocket server's live session and drain bookkeeping."""

    def __init__(
        self,
        *,
        manager: Any,
        max_sessions: int,
        runtime_supervisor: RuntimeSupervisor,
        runtime_id: str,
        session_factory: Callable[
            [ConnectionT],
            SessionT | None | Awaitable[SessionT | None],
        ],
        runtime_feedback: bool = False,
        capacity_reason: str = "Server is at the configured session limit",
        on_session: Callable[[SessionT], Callable[[], None] | None] | None = None,
        survivor_capacity: int = 1,
    ) -> None:
        self.manager = manager
        self.gate: CapacityGate[int] = CapacityGate(max_sessions)
        self._survivor_registry = SurvivorRegistry(
            supervisor=runtime_supervisor,
            root_id=runtime_id,
            capacity=survivor_capacity,
        )
        self._listener_wait_attempt = 0
        self._listener_wait_owner_id: str | None = None
        self._listener_wait_owned: OwnedTask[object] | None = None
        self._listener_wait_completed = False
        self._listener_wait_terminal_state = OwnerState.OPEN
        self._listener_wait_cancel_requested = False
        self._session_factory = session_factory
        self._runtime_feedback = runtime_feedback
        self._capacity_reason = capacity_reason
        self._on_session = on_session
        self._sessions: dict[int, SessionT] = {}
        self._connections: dict[int, ConnectionT] = {}
        self._connection_cleanup_retry: dict[int, ConnectionT] = {}
        self._handler_tasks: set[asyncio.Task[object]] = set()
        self._cleanup_task_scope = RuntimeTaskScope(
            owner_label=f"{runtime_id}-cleanup",
            member_name=_WEBSOCKET_CLEANUP_TASK,
            cohort=_WEBSOCKET_CLEANUP_COHORT,
            logger=logger,
            failure_message="WebSocket runtime cleanup task failed",
            drop_if_closed=False,
        )
        self._connection_close_task_scope = RuntimeTaskScope(
            owner_label=f"{runtime_id}-connection-close",
            member_name=_WEBSOCKET_CLOSE_TASK,
            cohort=_WEBSOCKET_CLOSE_COHORT,
            logger=logger,
            failure_message="WebSocket connection close task failed",
            drop_if_closed=False,
        )

    @property
    def survivor_registry(self) -> SurvivorRegistry:
        """Return the lifecycle-root registry shared by child cleanup scopes."""
        return self._survivor_registry

    @property
    def listener_cleanup_state(self) -> OwnerState:
        """Return whether the adopted listener cleanup is observably clean."""
        if self._listener_wait_completed:
            return OwnerState.CLOSED
        if self._listener_wait_owner_id is None:
            return self._listener_wait_terminal_state
        return self._survivor_registry.owner_state(self._listener_wait_owner_id)

    @property
    def listener_cleanup_metadata(self) -> tuple[OwnedTaskMetadata, ...]:
        """Return retained listener-cleanup metadata for postmortem inspection."""
        if self._listener_wait_owner_id is None:
            return ()
        return self._survivor_registry.reservations(self._listener_wait_owner_id)

    async def handle(self, connection: ConnectionT) -> None:
        """Build and run one session, deferring teardown while draining."""
        task = asyncio.current_task()
        if task is not None:
            self._handler_tasks.add(task)
        try:
            if not self.gate.try_acquire():
                reason = "Server is draining" if self.gate.is_draining else self._capacity_reason
                await connection.close(code=1013, reason=reason)  # type: ignore[attr-defined]
                return
            await self._run_connection(connection)
        finally:
            if task is not None:
                self._handler_tasks.discard(task)

    async def _run_connection(self, connection: ConnectionT) -> None:
        key = id(connection)
        cleanup: Callable[[], None] | None = None
        # A connection can spend meaningful time in an asynchronous preflight
        # (for example Twilio authentication) before it yields a Session. It
        # still needs to be visible to drain: cancellation of its handler is
        # not enough to make every websocket implementation close the accepted
        # socket.
        self._connections[key] = connection
        try:
            created = self._session_factory(connection)
            session = await created if isinstance(created, Awaitable) else created
            if session is None:
                return
            # The session is not drainable until manager.add() has completed
            # Session.start(). A drain during startup closes the already
            # registered connection and cancels this handler, leaving
            # Session.start() to roll itself back.
            if self._on_session is not None:
                cleanup = self._on_session(session)
            if self._runtime_feedback:
                from easycat.helpers import attach_runtime_feedback

                attach_runtime_feedback(cast("Session", session))
            await self.manager.add(key, session)
            if self.gate.is_draining:
                # Shutdown began in the final scheduling window of startup.
                # Roll the newly-started session back instead of publishing it
                # after the drain snapshot has already been taken.
                await self.manager.remove(key)
                return
            self.gate.track(key)
            self._sessions[key] = session
            try:
                await connection.wait_closed()  # type: ignore[attr-defined]
            finally:
                if not self.gate.is_draining:
                    await self.manager.remove(key)
        finally:
            if cleanup is not None:
                cleanup()
            self.gate.untrack(key)
            self._sessions.pop(key, None)
            self._connections.pop(key, None)
            self.gate.release()

    def start_draining(self, server: object) -> None:
        """Reject new work and stop accepting without severing live sockets."""
        self.gate.start_draining()
        server.close(close_connections=False)  # type: ignore[attr-defined]

    async def drain(
        self,
        server: object,
        *,
        drain_timeout_s: float,
        force_timeout_s: float,
    ) -> None:
        """Drain sessions, then close surviving sockets and reap handlers."""
        listener_error: Exception | None = None
        try:
            self.start_draining(server)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            # A raw WebSocket listener close is synchronous, but it can still
            # fail (for example from an event-loop/server implementation
            # error). Its established connections and sessions remain our
            # responsibility, so preserve the error until every downstream
            # drain stage has had a chance to run.
            listener_error = exc
        force_deadline = await self.gate.drain(
            self._active_session_pairs,
            drain_timeout_s=max(drain_timeout_s, 0.0),
            force_after=True,
            force_timeout_s=max(force_timeout_s, 0.0),
        )
        assert force_deadline is not None
        close_report = _WebSocketCloseReport()
        close_candidates = dict(self._connections)
        close_candidates.update(self._connection_cleanup_retry)
        close_candidates_by_identity = {
            id(connection): (key, connection) for key, connection in close_candidates.items()
        }
        try:
            close_report = await close_websocket_connections(
                close_candidates.values(),
                task_scope=self._connection_close_task_scope,
                timeout_s=_remaining_timeout(force_deadline),
            )
            self._connection_cleanup_retry = {
                close_candidates_by_identity[identity][0]: close_candidates_by_identity[identity][
                    1
                ]
                for identity in close_report.unsuccessful_ids
                if identity in close_candidates_by_identity
            }
        finally:
            await self._connection_close_task_scope.release_standalone_if_empty()
        await cancel_handler_tasks(
            self._handler_tasks,
            timeout_s=_remaining_timeout(force_deadline),
        )
        await self._bounded_listener_wait(
            server.wait_closed,  # type: ignore[attr-defined]
            deadline=force_deadline,
            label="WebSocket server handlers",
        )
        try:
            sweep_completed, sweep_result = await self._bounded_cleanup(
                self.manager.stop_all(),
                timeout_s=_remaining_timeout(force_deadline),
                label="WebSocket sessions",
            )
        finally:
            await self._cleanup_task_scope.release_standalone_if_empty()
        sweep_error: RuntimeError | None = None
        if isinstance(sweep_result, SessionStopReport) and log_session_stop_failures(
            sweep_result,
            context="WebSocket session shutdown",
            log=logger,
        ):
            sweep_error = RuntimeError(
                f"WebSocket session shutdown retained {len(sweep_result.failures)} session(s)"
            )
        # Preserve these ownership ledgers when cancellation or an unexpected
        # cleanup error aborts the sequence or the manager retains a failed
        # session. A later drain can then retry the manager-owned stop and still
        # close the established sockets/reap their handlers.
        if sweep_completed and sweep_error is None:
            self._sessions.clear()
            self._connections.clear()
            self._connections.update(self._connection_cleanup_retry)
        if listener_error is not None:
            raise listener_error
        if sweep_error is not None:
            raise sweep_error
        if close_report.failed_ids:
            raise RuntimeError(
                "WebSocket connection shutdown retained "
                f"{len(close_report.failed_ids)} connection(s)"
            )

    def _active_session_pairs(self) -> list[tuple[int, SessionT]]:
        return [
            (key, self._sessions[key]) for key in self.gate.active_keys() if key in self._sessions
        ]

    async def _bounded_cleanup(
        self,
        awaitable: Awaitable[object],
        *,
        timeout_s: float,
        label: str,
    ) -> tuple[bool, object | None]:
        task = self._cleanup_task_scope.create_task(
            _await_cleanup_result(awaitable),
            task_name="easycat-websocket-runtime-cleanup",
        )
        assert task is not None
        completed = await wait_for_owned_future(task, timeout_s=timeout_s)
        if not completed:
            logger.warning("%s did not close within force timeout %ss", label, timeout_s)
            return False, None
        return True, task.result()

    async def _bounded_listener_wait(
        self,
        factory: Callable[[], Awaitable[object]],
        *,
        deadline: float,
        label: str,
    ) -> tuple[bool, object | None]:
        """Run or retry the one WS0.1b-owned listener cleanup stage."""
        if self._listener_wait_completed:
            return True, None
        while True:
            owned = self._listener_wait_owned
            if owned is None:
                if self._listener_wait_owner_id is None:
                    self._listener_wait_attempt += 1
                    self._listener_wait_terminal_state = OwnerState.OPEN
                    self._listener_wait_owner_id = (
                        f"{self._survivor_registry.root_id}:listener_wait_closed:"
                        f"{self._listener_wait_attempt}"
                    )

                async def wait_closed() -> object:
                    return await factory()

                owned = await start_owned(
                    wait_closed,
                    registry=self._survivor_registry,
                    owner_id=self._listener_wait_owner_id,
                    task_name="websocket.listener_wait_closed",
                )
                self._listener_wait_owned = owned

            try:
                outcome = await hard_timeout(owned, deadline)
            except asyncio.CancelledError:
                self._listener_wait_cancel_requested = True
                raise
            if outcome.status is not HardTimeoutStatus.COMPLETED:
                self._listener_wait_cancel_requested = True
                logger.warning(
                    "%s did not close before the force deadline (%s)",
                    label,
                    outcome.status.value,
                )
                return False, None

            owner_id = self._listener_wait_owner_id
            assert owner_id is not None
            self._survivor_registry.close_owner(owner_id)
            self._listener_wait_terminal_state = OwnerState.CLOSED
            self._listener_wait_owned = None
            self._listener_wait_owner_id = None
            expected_cancel = self._listener_wait_cancel_requested and isinstance(
                outcome.error,
                asyncio.CancelledError,
            )
            self._listener_wait_cancel_requested = False
            if expected_cancel:
                # The prior hard deadline requested this cancellation. The
                # legacy caller treated that as an incomplete cleanup rather
                # than a listener failure, so retry the factory under a fresh
                # owner attempt instead of changing exception policy.
                continue
            if outcome.error is not None:
                raise outcome.error
            self._listener_wait_completed = True
            return True, owned.task.result()


async def _await_cleanup_result(awaitable: Awaitable[object]) -> object:
    """Normalize a cleanup awaitable into the WebSocket runtime's task scope."""
    return await awaitable
