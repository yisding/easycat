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

    A key stays registered until its session has stopped without an error, so a failed
    or cancelled stop can be tried again. Any number of callers may stop the same
    session: :meth:`Session.stop` lets a later caller join the stop in progress, and a
    ``force=True`` caller take it over.

    :meth:`stop_all` and :meth:`remove` do not tell the body of a :meth:`connection`
    block that its session has stopped. Cancel the task that runs the block first.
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
        """Return the keys of the sessions that have not stopped yet."""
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
        """Stop every session, and report each one that failed.

        A failure does not keep the others from stopping, and that session stays
        registered, so that a later call can try again.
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

        ``show_transcript=True`` prints what is said to the terminal.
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
        return False
    return True


__all__ = [
    "SessionManager",
    "SessionStopFailure",
    "SessionStopReport",
    "log_session_stop_failures",
]
