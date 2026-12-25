"""Session manager utilities for multi-connection servers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Generic

from typing_extensions import TypeVar

from easycat._internal.event_tasks import RuntimeTaskScope
from easycat._launch.terminal import print_transcript
from easycat.session._session import Session

logger = logging.getLogger(__name__)

#: The sessions are found by this key: with :meth:`SessionManager.run`, by their id.
TKey = TypeVar("TKey", default=str)


@dataclass(frozen=True, slots=True)
class SessionStopFailure(Generic[TKey]):
    """One session teardown failure captured by :meth:`SessionManager.stop_all`."""

    key: TKey
    exception: BaseException


@dataclass(frozen=True, slots=True)
class SessionStopReport(Generic[TKey]):
    """Best-effort aggregate result returned by :meth:`SessionManager.stop_all`."""

    attempted_keys: tuple[TKey, ...]
    stopped_keys: tuple[TKey, ...]
    failures: tuple[SessionStopFailure[TKey], ...]

    @property
    def ok(self) -> bool:
        """Whether every attempted session stopped successfully."""
        return not self.failures

    @property
    def failed_keys(self) -> tuple[TKey, ...]:
        """Keys whose teardown raised or was cancelled."""
        return tuple(failure.key for failure in self.failures)


@dataclass(frozen=True, slots=True)
class SessionStopAbandonReport(Generic[TKey]):
    """Result of abandoning manager-owned stop tasks at a hard deadline."""

    attempted_keys: tuple[TKey, ...]
    cancelled_keys: tuple[TKey, ...]
    retained_keys: tuple[TKey, ...]
    failures: tuple[SessionStopFailure[TKey], ...]

    @property
    def ok(self) -> bool:
        """Whether no stop task or session registration remains owned."""
        return not self.retained_keys and not self.failures


def log_session_stop_failures(
    report: SessionStopReport[TKey],
    *,
    context: str,
    log: logging.Logger,
) -> bool:
    """Log an aggregate stop failure with the retained keys and causes.

    Returns ``True`` when the report contains failures so lifecycle owners can
    keep their own resource ledgers and reject restart until a retry succeeds.
    """
    if report.ok:
        return False
    details = ", ".join(
        f"{failure.key!r} ({type(failure.exception).__name__}: {failure.exception})"
        for failure in report.failures
    )
    log.error(
        "%s failed to stop %d of %d session(s); retained for retry: %s",
        context,
        len(report.failures),
        len(report.attempted_keys),
        details,
    )
    return True


class SessionManager(Generic[TKey]):
    """Track and lifecycle-manage many EasyCat sessions in one process.

    A server needs two calls::

        await manager.run(session)    # in each connection's handler
        await manager.stop_all()      # when the server shuts down

    :meth:`connection`, :meth:`add` and :meth:`finish` are for servers that have
    something of their own to do between start and stop.

    Concurrency contract:

    - This manager relies on :meth:`Session.stop` being idempotent. A session
      may be stopped by :meth:`remove`, :meth:`stop_all`, the ``finally`` block
      of :meth:`run` or :meth:`connection`, or an external caller; any
      combination of these must be safe. ``Session.stop`` satisfies this with a
      ``_stop_task`` ownership protocol rather than an early-return: the first
      caller becomes the owner, and a later caller *joins* that in-flight
      teardown (through a shield, so its own cancellation stays its own) and
      observes the owner's outcome — including a re-raised teardown exception.
      A ``force=True`` caller may supersede a graceful owner: it takes
      ownership, cancels the previous owner, and runs the force path, and any
      concurrent force caller then joins the new owner instead of racing a
      second teardown. Calls after teardown has finished re-run the idempotent
      tail (transferred provider close retries, debug-backend finalization),
      which is safe but is not a no-op — so do not "simplify" this into an
      early return.
    - :meth:`connection` and :meth:`stop_all` (or :meth:`remove`) must **not**
      be used concurrently on overlapping keys. ``stop_all``/``remove`` tear
      the session down without signalling an in-flight ``connection`` body, so
      application code still inside the ``yield`` would be operating on an
      already-stopped session with no notification. If you need to force-stop
      sessions that may be in active ``connection`` blocks, coordinate
      cancellation at the call site (e.g. cancel the tasks running those
      blocks) before invoking ``stop_all``.
    - A key remains registered until its stop completes successfully. If a
      caller awaiting :meth:`remove` or :meth:`stop_all` is cancelled, the
      retained entry can be retried with ``force=True`` after the original stop
      coroutine has unwound.
    """

    def __init__(self) -> None:
        self._sessions: dict[TKey, Session] = {}
        self._stop_tasks: dict[TKey, tuple[Session, asyncio.Task[None], bool]] = {}
        self._stop_task_scope = RuntimeTaskScope(
            owner_label="session-manager",
            member_name="session_stop",
            cohort="session-stop",
            logger=logger,
            failure_message="Session stop task failed",
            drop_if_closed=False,
            release_standalone_when_idle=True,
        )
        self._force_requested: set[TKey] = set()
        self._lock = asyncio.Lock()

    def get(self, key: TKey) -> Session | None:
        return self._sessions.get(key)

    def active_keys(self) -> tuple[TKey, ...]:
        """Return a snapshot of session keys that still require teardown.

        A key remains present until its owned stop task completes successfully.
        Server lifecycle owners use this after :meth:`stop_all` to distinguish
        a genuinely clean sweep from one whose per-session failures were
        intentionally gathered so every session received a stop attempt.
        """
        return tuple(self._sessions)

    async def run(self: SessionManager[str], session: Session) -> None:
        """Run one conversation from start to stop, tracked by its ``session_id``.

        Like :meth:`Session.run`, and :meth:`stop_all` can reach the session
        meanwhile; this then returns once the session has stopped. The session
        leaves the registry when its stop succeeds, also after a failed start.
        """
        key = session.session_id
        await self._track(key, session)
        try:
            await session.start()
            await session.wait_ended()
        finally:
            # Not if the session has already been stopped and removed: another
            # one may be running under this id by now.
            if self.get(key) is session:
                await self.finish(key)

    async def _track(self, key: TKey, session: Session) -> None:
        async with self._lock:
            if key in self._sessions:
                raise ValueError(f"Session key already exists: {key}")
            self._force_requested.discard(key)
            self._sessions[key] = session

    async def add(self, key: TKey, session: Session) -> Session:
        """Start one session and keep it under *key* until :meth:`remove`.

        When the start fails, the session is stopped and its key is free again.
        """
        await self._track(key, session)
        try:
            await session.start()
        except BaseException:
            # The journal is open since the session was made, so a session that never
            # ran needs its stop too. Not if remove() or stop_all() has stopped it
            # already: another session may have this key by now.
            if self.get(key) is session:
                await self.finish(key)
            raise
        return session

    async def finish(self, key: TKey) -> None:
        """Stop a session whose conversation is over, by force when it does not stop otherwise.

        For whoever served the caller, because nobody comes back later to retry. A session
        whose graceful stop failed would keep its tasks and its key until the server stops.
        """
        try:
            await self.remove(key)
        except Exception:  # noqa: BLE001 logged with its cause where the stop failed
            logger.warning("Session %s is stopped by force", key)
            await self.remove(key, force=True)

    async def remove(self, key: TKey, *, force: bool = False) -> None:
        """Stop one session, dropping its key only after successful teardown.

        The manager owns one stop task per key. Cancelling a caller waiting on
        graceful removal therefore does not lose ownership of the in-flight
        stop, and a later forced removal can cancel that exact task before
        entering ``stop(force=True)``.
        """
        while True:
            operation = await self._prepare_stop(key, force=force)
            if operation is None:
                return
            task, force_requested, operation_force = operation
            if force_requested and not operation_force:
                task.cancel()

            try:
                completed = await _await_owned_stop(task)
            except Exception:
                if force_requested and not operation_force:
                    # A failing graceful cancellation must not suppress the
                    # requested force attempt.
                    continue
                raise
            if not completed:
                # A concurrent force escalation cancelled the owned graceful
                # task. Loop so every waiter joins the replacement force task.
                continue

            if force_requested and not operation_force:
                # A cancellation-resistant graceful stop may complete normally
                # after cancellation. Its completion callback either removed
                # the session or retained it after an error; re-check both
                # pieces of keyed state before deciding whether force is needed.
                continue
            return

    async def _prepare_stop(
        self,
        key: TKey,
        *,
        force: bool,
    ) -> tuple[asyncio.Task[None], bool, bool] | None:
        """Return the current keyed stop operation, creating it when needed."""
        async with self._lock:
            session = self._sessions.get(key)
            if session is None:
                self._force_requested.discard(key)
                return None
            if force:
                self._force_requested.add(key)
            force_requested = key in self._force_requested
            operation = self._stop_tasks.get(key)
            if operation is not None and operation[1].done():
                self._finish_stop(key, operation[0], operation[1])
                session = self._sessions.get(key)
                if session is None:
                    return None
                operation = None
            if operation is None or operation[0] is not session:
                stop = session.stop(force=True) if force_requested else session.stop()
                task = self._stop_task_scope.create_task(
                    stop,
                    task_name="easycat-session-stop",
                )
                assert task is not None
                operation = (session, task, force_requested)
                self._stop_tasks[key] = operation
                task.add_done_callback(partial(self._finish_stop, key, session))
            return operation[1], force_requested, operation[2]

    async def stop_all(self, *, force: bool = False) -> SessionStopReport[TKey]:
        """Attempt every teardown and return per-session success/failure details.

        A failure never short-circuits the remaining stop attempts. Sessions
        whose teardown fails remain registered for a later retry, and the same
        exceptions logged by the owned stop tasks are returned in ``failures``
        so callers do not have to infer a partial sweep from log output or
        :meth:`active_keys`.
        """
        async with self._lock:
            keys = list(self._sessions)
        results = await asyncio.gather(
            *(self.remove(key, force=force) for key in keys),
            return_exceptions=True,
        )
        stopped: list[TKey] = []
        failures: list[SessionStopFailure[TKey]] = []
        for key, result in zip(keys, results, strict=True):
            if isinstance(result, BaseException):
                failures.append(SessionStopFailure(key=key, exception=result))
            else:
                stopped.append(key)
        return SessionStopReport(
            attempted_keys=tuple(keys),
            stopped_keys=tuple(stopped),
            failures=tuple(failures),
        )

    async def abandon_pending_stops(self) -> SessionStopAbandonReport[TKey]:
        """Cancel actual keyed stop tasks after their owner's hard deadline.

        Callers normally cancel only their ``remove``/``stop_all`` waiters;
        those waiters deliberately shield the manager-owned per-key task so a
        later force sweep can retry it. A process-level hard deadline is the
        one point where that ownership must be resolved explicitly. This
        method requests cancellation and gives cooperative tasks one loop
        turn. A cancelled stop task is reaped, but its session stays registered:
        cancellation proves that no worker leaked, not that provider/session
        teardown completed successfully.

        Cancellation-resistant tasks and tasks that raised stay registered so
        a lifecycle owner can report the failure, fence restart, and retry.
        """
        async with self._lock:
            operations = tuple(
                (key, session, task) for key, (session, task, _force) in self._stop_tasks.items()
            )
            for _key, _session, task in operations:
                if not task.done():
                    task.cancel()

        if operations:
            # Match the hard-deadline contract used throughout the runtime:
            # cooperative cancellation gets one scheduling turn, while work
            # that resists cancellation remains strongly owned for retry.
            await asyncio.sleep(0)

        cancelled: list[TKey] = []
        failures: list[SessionStopFailure[TKey]] = []
        async with self._lock:
            for key, session, task in operations:
                if not task.done():
                    continue
                # Settle scope ownership synchronously. The task's ordinary
                # done callback may not run until the next loop turn, while a
                # hard-abandon caller must return with no terminal task leak.
                self._stop_task_scope.discard_task(task)
                if task.cancelled():
                    operation = self._stop_tasks.get(key)
                    if operation is not None and operation[0] is session and operation[1] is task:
                        self._stop_tasks.pop(key, None)
                    if self._sessions.get(key) is session:
                        self._force_requested.add(key)
                    cancelled.append(key)
                    continue
                error = task.exception()
                if error is not None:
                    failures.append(SessionStopFailure(key=key, exception=error))
                else:
                    # Done callbacks normally settle this bookkeeping before
                    # the lock is reacquired. Make the outcome deterministic
                    # if callback scheduling has not run yet.
                    self._finish_stop(key, session, task)
            retained = tuple(self._sessions)

        await self._stop_task_scope.release_standalone_if_empty()
        return SessionStopAbandonReport(
            attempted_keys=tuple(key for key, _session, _task in operations),
            cancelled_keys=tuple(cancelled),
            retained_keys=retained,
            failures=tuple(failures),
        )

    def _finish_stop(
        self,
        key: TKey,
        session: Session,
        task: asyncio.Task[None],
    ) -> None:
        """Finalize manager bookkeeping for an owned stop task."""
        operation = self._stop_tasks.get(key)
        if operation is not None and operation[0] is session and operation[1] is task:
            self._stop_tasks.pop(key, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            if self._sessions.get(key) is session:
                self._sessions.pop(key, None)
                self._force_requested.discard(key)
        else:
            logger.error("Failed to stop session %s: %s", key, error)

    @asynccontextmanager
    async def connection(
        self,
        key: TKey,
        session: Session,
        *,
        show_transcript: bool = False,
    ) -> AsyncIterator[Session]:
        """Manage a session's lifetime within an ``async with`` block.

        The ``finally`` clause always calls :meth:`finish`, so ``session.stop``
        may run even if it was already stopped elsewhere (e.g. by
        :meth:`stop_all`); this is safe only because ``Session.stop`` is
        idempotent. ``show_transcript=True`` prints what is said to the terminal.
        Do not run :meth:`stop_all`/:meth:`remove` on this key
        concurrently with the ``yield`` body (see class docstring).
        """
        if show_transcript:
            print_transcript(session)

        await self.add(key, session)
        try:
            yield session
        finally:
            await self.finish(key)


async def _await_owned_stop(task: asyncio.Task[None]) -> bool:
    """Shield a manager-owned stop and distinguish child from caller cancellation."""
    current = asyncio.current_task()
    # Preserve a cancellation already pending at helper entry. A previously
    # caught request keeps cancelling() non-zero but does not raise here.
    if current is not None and current.cancelling():
        await asyncio.sleep(0)
    cancellation_requests = current.cancelling() if current is not None else 0
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        if current is not None and current.cancelling() > cancellation_requests:
            raise
        if task.cancelled():
            return False
        return False
    return True


__all__ = [
    "SessionManager",
    "SessionStopAbandonReport",
    "SessionStopFailure",
    "SessionStopReport",
    "log_session_stop_failures",
]
