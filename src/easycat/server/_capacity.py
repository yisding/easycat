"""Shared capacity and draining state for the multi-session servers.

:class:`CapacityGate` keeps the session cap and drain sequence identical across
the WebRTC, WebSocket, and WebTransport servers and
:class:`~easycat.server.voice_server.VoiceServer`. It imports no transport
library and holds nothing else: ``SessionManager`` remains the registry that
owns sessions, and each transport keeps its own per-connection factory.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Hashable, Iterable
from functools import partial
from typing import Any, Generic, TypeVar, cast, overload

from easycat._numeric import is_finite_number
from easycat.runtime._event_tasks import RuntimeTaskScope, wait_for_owned_future

KeyT = TypeVar("KeyT", bound=Hashable)
logger = logging.getLogger(__name__)

_CAPACITY_DRAIN_TASK = "capacity_gate_drain"
_CAPACITY_DRAIN_COHORT = "capacity-gate-drain"


def _validate_timeout(name: str, value: object, *, allow_none: bool = False) -> None:
    if allow_none and value is None:
        return
    if not is_finite_number(value) or value < 0:
        raise ValueError(f"{name} must be a finite number >= 0")


def _validate_poll_interval(name: str, value: object) -> None:
    if not is_finite_number(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number > 0")


def _validate_max_sessions(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("max_sessions must be an integer >= 1")  # noqa: TRY004 domain-specific validation error
    if value < 1:
        raise ValueError("max_sessions must be >= 1")


class CapacityGate(Generic[KeyT]):
    """Bounded capacity + draining state for one server process.

    Owns the count of reserved slots (at most ``max_sessions``), the set of
    active connection keys, and the ``draining`` flag:

    * :meth:`try_acquire` — reserve a slot (``False`` when draining OR full),
      mirroring the existing ``session_slots.locked()`` rejection.
    * :meth:`release` — return a reserved slot.
    * :meth:`track` / :meth:`untrack` — add/remove a connection key from the
      active set (drives ``active_count`` and the drain wait).
    * :meth:`start_draining` / :attr:`is_draining` — the draining flag.
    * :meth:`drain` — wait for the active set to empty up to a timeout, then
      escalate by force-stopping the remaining sessions.
    """

    def __init__(self, max_sessions: int) -> None:
        _validate_max_sessions(max_sessions)
        self._max_sessions = max_sessions
        # A reservation counter rather than an ``asyncio.Semaphore``: the serve
        # helpers want a non-blocking reject-when-full check (the existing
        # ``session_slots.locked()`` rejection), never a coroutine that blocks
        # until a slot frees. A plain counter expresses that intent directly and
        # keeps the gate usable from sync handler guards.
        self._reserved = 0
        self._active: set[KeyT] = set()
        self._draining = False
        self._drain_task_scope = RuntimeTaskScope(
            owner_label="capacity-gate-drain",
            member_name=_CAPACITY_DRAIN_TASK,
            cohort=_CAPACITY_DRAIN_COHORT,
            logger=logger,
            failure_message="CapacityGate drain task failed",
            drop_if_closed=False,
            release_standalone_when_idle=True,
        )
        self._drain_task_serial = 0

    # ── Capacity ─────────────────────────────────────────────────────

    @property
    def max_sessions(self) -> int:
        """The configured concurrent-session cap."""
        return self._max_sessions

    @property
    def active_count(self) -> int:
        """The number of currently-tracked active connections."""
        return len(self._active)

    @property
    def reserved_count(self) -> int:
        """The number of currently-reserved capacity slots."""
        return self._reserved

    def try_acquire(self) -> bool:
        """Reserve a capacity slot, or return ``False``.

        Returns ``False`` when the gate is draining OR all slots are reserved —
        mirroring the existing ``session_slots.locked()`` rejection in both
        serve helpers (so an over-capacity connection is rejected rather than
        blocking). On success the reservation counter is incremented; the caller
        must pair it with exactly one :meth:`release`.
        """
        if self._draining or self._reserved >= self._max_sessions:
            return False
        self._reserved += 1
        return True

    def release(self) -> None:
        """Return a previously-reserved capacity slot (never below zero)."""
        if self._reserved > 0:
            self._reserved -= 1

    # ── Active-set tracking ──────────────────────────────────────────

    def track(self, key: KeyT) -> None:
        """Add ``key`` to the active set (used to drive draining)."""
        self._active.add(key)

    def untrack(self, key: KeyT) -> None:
        """Remove ``key`` from the active set (idempotent)."""
        self._active.discard(key)

    def active_keys(self) -> tuple[KeyT, ...]:
        """Snapshot the active-connection keys."""
        return tuple(self._active)

    # ── Draining ─────────────────────────────────────────────────────

    @property
    def is_draining(self) -> bool:
        """Whether the gate is draining (rejecting new connections)."""
        return self._draining

    def start_draining(self) -> None:
        """Flip the draining flag so :meth:`try_acquire` rejects new connections."""
        self._draining = True

    def stop_draining(self) -> None:
        """Clear the draining flag so :meth:`try_acquire` accepts again.

        Used when a stopped server is reset for reuse: a drained gate must NOT
        stay in draining mode, or a restarted server would bind its listeners
        but reject every new connection as "draining" (readiness never recovers).
        """
        self._draining = False

    async def wait_drained(self, *, timeout_s: float, poll_interval_s: float = 0.05) -> bool:
        """Wait for active connections to disappear without stopping sessions."""
        _validate_timeout("timeout_s", timeout_s)
        _validate_poll_interval("poll_interval_s", poll_interval_s)
        if self.active_count == 0:
            return True
        deadline = asyncio.get_running_loop().time() + timeout_s
        while self.active_count > 0:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(poll_interval_s, remaining))
        return True

    async def drain(
        self,
        sessions_for_keys: Callable[[], Iterable[tuple[KeyT, object]]],
        *,
        drain_timeout_s: float,
        force_after: bool = True,
        force_timeout_s: float | None = None,
        stop_for_key: Callable[[KeyT, bool], object] | None = None,
    ) -> float | None:
        """Drive each active session GRACEFULLY, then force-escalate the stragglers.

        ``sessions_for_keys`` returns the ``(key, session)`` pairs that are
        active when called. The collaborator OWNS the per-session stop here —
        the ``VoiceServer`` ``/ws`` handler defers its teardown to this method
        while draining (see ``VoiceServer._teardown_ws_session``), so this is the
        single, effective stop. It does NOT route draining through
        ``SessionManager`` (which has no draining state).

        The drain owns the stop so there is one lifecycle authority per session
        during server shutdown. :meth:`~easycat.session._session.Session.stop`
        can now force-preempt an in-progress graceful stop, while session-like
        integrations with older idempotency-only semantics are still handled by
        the follow-on task cancellation:

        1. Snapshot the active ``(key, session)`` pairs and launch a graceful
           ``session.stop()`` task for each.
        2. Wait up to ``drain_timeout_s`` for every graceful stop to finish; if
           they all complete in time, the drain stayed graceful (no force).
        3. For any session whose graceful stop did NOT finish, CANCEL and reap
           the still-pending graceful task first. This also supports session-like
           integrations that retain idempotency-only stop semantics.
        4. Call ``session.stop(force=True)`` after the cancelled graceful task
           has unwound, so the force path owns backend teardown.
        5. Untrack every drained key.

        ``drain_timeout_s <= 0`` (the ``force=True`` path) collapses the grace
        window to zero so every session is force-escalated immediately.

        ``force_timeout_s`` (default ``None`` = unbounded) is one hard deadline
        for the concurrent forced phase. Work still running at the deadline
        remains owned in the background rather than making the caller wait for
        cancellation-resistant teardown.
        """
        _validate_timeout("drain_timeout_s", drain_timeout_s)
        _validate_timeout("force_timeout_s", force_timeout_s, allow_none=True)
        pairs = list(sessions_for_keys())
        if not pairs:
            return _deadline_after(force_timeout_s)

        # (1) launch the single graceful stop per active session. Servers pass a
        # keyed manager callback so handler cleanup and drain escalation share
        # one owned stop task. Direct CapacityGate users retain the session.stop
        # fallback.
        graceful: dict[KeyT, tuple[object, asyncio.Task[None] | None]] = {}
        for key, session in pairs:
            result = _call_stop(key, session, force=False, stop_for_key=stop_for_key)
            if result is None:
                # Nothing to stop; just drop it from the active set.
                self.untrack(key)
                continue
            task = (
                self._start_drain_task(
                    _await_stop_result(result),
                    stage="graceful",
                )
                if isinstance(result, Awaitable)
                else None
            )
            graceful[key] = (session, task)

        # (2) wait up to the grace window for the graceful stops to complete.
        pending_tasks = [t for _, t in graceful.values() if t is not None]
        try:
            if pending_tasks and drain_timeout_s > 0:
                await asyncio.wait(pending_tasks, timeout=max(drain_timeout_s, 0.0))
        finally:
            force_deadline = _deadline_after(force_timeout_s)
            # Teardown ownership survives cancellation of the caller running
            # drain. This prevents graceful tasks from becoming detached and
            # preserves a keyed path for later force escalation.
            finish_task = self._start_drain_task(
                self._finish_drain(
                    graceful,
                    force_after=force_after,
                    force_deadline=force_deadline,
                    stop_for_key=stop_for_key,
                ),
                stage="finish",
            )

        await asyncio.shield(finish_task)
        return force_deadline

    async def _finish_drain(
        self,
        graceful: dict[KeyT, tuple[object, asyncio.Task[None] | None]],
        *,
        force_after: bool,
        force_deadline: float | None,
        stop_for_key: Callable[[KeyT, bool], object] | None,
    ) -> None:
        """Escalate all remaining sessions concurrently under one deadline."""
        escalations: list[asyncio.Task[None]] = []
        for key, (session, task) in graceful.items():
            escalation = self._start_drain_task(
                _escalate_graceful_stop(
                    key,
                    session,
                    task,
                    force_after=force_after,
                    stop_for_key=stop_for_key,
                ),
                stage="escalate",
            )
            escalation.add_done_callback(partial(self._untrack_after_escalation, key))
            escalations.append(escalation)
        if escalations:
            await _safe_await(
                asyncio.gather(*escalations, return_exceptions=True),
                timeout_s=_remaining_timeout(force_deadline),
            )
        for key in graceful:
            self.untrack(key)

    def _untrack_after_escalation(self, key: KeyT, _task: asyncio.Task[None]) -> None:
        self.untrack(key)

    def _start_drain_task(
        self,
        coro: Coroutine[Any, Any, None],
        *,
        stage: str,
    ) -> asyncio.Task[None]:
        """Start one named drain worker under the gate's lifecycle owner."""
        self._drain_task_serial += 1
        task = self._drain_task_scope.create_task(
            coro,
            task_name=f"easycat-capacity-drain-{stage}-{self._drain_task_serial}",
        )
        assert task is not None
        return cast("asyncio.Task[None]", task)


def _deadline_after(timeout_s: float | None) -> float | None:
    if timeout_s is None:
        return None
    return asyncio.get_running_loop().time() + max(timeout_s, 0.0)


@overload
def _remaining_timeout(deadline: float) -> float: ...


@overload
def _remaining_timeout(deadline: None) -> None: ...


def _remaining_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(deadline - asyncio.get_running_loop().time(), 0.0)


def _call_stop(
    key: KeyT,
    session: object,
    *,
    force: bool,
    stop_for_key: Callable[[KeyT, bool], object] | None,
) -> object | None:
    if stop_for_key is not None:
        return stop_for_key(key, force)
    stop = getattr(session, "stop", None)
    if stop is None:
        return None
    return stop(force=force)


async def _await_stop_result(awaitable: Awaitable[object]) -> None:
    """Normalize an arbitrary session stop awaitable into an owned coroutine."""
    await awaitable


async def _escalate_graceful_stop(
    key: KeyT,
    session: object,
    task: asyncio.Task[None] | None,
    *,
    force_after: bool,
    stop_for_key: Callable[[KeyT, bool], object] | None,
) -> None:
    """Reap, force-escalate, or cancel one session's graceful-stop task.

    * Graceful already completed (``task.done()``) — reap it, no escalation.
    * Still pending and ``force_after`` — cancel and reap the pending graceful
      task, then call ``stop(force=True)`` after its ``_stopping`` guard clears.
    * Still pending and NOT ``force_after`` — cancel it rather than block on a
      teardown that may never complete.

    The containing drain applies one shared hard deadline across every
    escalation, so session count does not multiply the forced-shutdown bound.
    """
    if task is not None and task.done():
        await _safe_await(task)
        return
    if task is not None:
        task.cancel()
        await _safe_await(task)
    if force_after:
        result = _call_stop(key, session, force=True, stop_for_key=stop_for_key)
        if isinstance(result, Awaitable):
            await _safe_await(result)


async def _safe_await(awaitable: Awaitable[object], *, timeout_s: float | None = None) -> None:
    """Await ``awaitable`` swallowing errors so one bad teardown cannot abort drain.

    When ``timeout_s`` is set, the await uses a hard deadline that does not wait
    for cancellation-resistant teardown.

    A :class:`asyncio.CancelledError` is swallowed ONLY when it belongs to the
    teardown awaitable being reaped — e.g. a graceful-stop task
    :func:`_escalate_graceful_stop` just cancelled, whose ``CancelledError``
    surfaces here when awaited. The drain's OWN cancellation must NOT be
    swallowed: if an outer caller cancels the task running
    :meth:`CapacityGate.drain` / :meth:`VoiceServer.stop`,
    ``current_task().cancelling()`` increases while this await is in progress
    and the cancellation is re-raised so cooperative cancellation is honored
    (the same idiom as
    :mod:`easycat.runtime.scope` and :mod:`easycat.config._telephony_wiring`).
    """
    current_task = asyncio.current_task()
    # Deliver a cancellation already pending at helper entry before recording
    # the stale-request baseline. A previously caught request leaves
    # cancelling() non-zero but does not raise at this checkpoint.
    if current_task is not None and current_task.cancelling():
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            await _discard_awaitable(awaitable)
            raise
    cancellation_requests = current_task.cancelling() if current_task is not None else 0
    if timeout_s is not None and not isinstance(awaitable, asyncio.Future):
        await _discard_awaitable(awaitable)
        raise TypeError("Timed _safe_await requires an already-owned Future or Task")
    try:
        if timeout_s is not None:
            completed = await wait_for_owned_future(
                cast("asyncio.Future[object]", awaitable),
                timeout_s=timeout_s,
            )
            if not completed:
                cast("asyncio.Future[object]", awaitable).add_done_callback(_observe_future_result)
        else:
            await awaitable
    except asyncio.CancelledError:
        if current_task is not None and current_task.cancelling() > cancellation_requests:
            raise
    except Exception:  # noqa: BLE001, S110  # pragma: no cover - defensive teardown
        pass


def _observe_future_result(future: asyncio.Future[object]) -> None:
    """Consume a late teardown wrapper result after its hard timeout."""
    if future.cancelled():
        return
    try:
        future.exception()
    except asyncio.CancelledError:
        pass


async def _discard_awaitable(awaitable: Awaitable[object]) -> None:
    """Cancel an owned future or close a coroutine that was never started."""
    if isinstance(awaitable, asyncio.Future):
        awaitable.cancel()
        await asyncio.gather(awaitable, return_exceptions=True)
    elif isinstance(awaitable, Coroutine):
        awaitable.close()
