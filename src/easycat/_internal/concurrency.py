"""Limited waits for tasks, and a place for the tasks that do not end in time.

A provider's cleanup can ignore its cancellation. The waits here give up at a deadline
and *park* such a task: a registry keeps a reference to it until it ends, and allows only
so many of them. :mod:`easycat._internal.task_scope` builds on this and decides who waits
for how long. This module imports nothing from the rest of the package.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Generic, TypeVar, cast

__all__ = [
    "CleanupSettlement",
    "HardTimeoutOutcome",
    "HardTimeoutStatus",
    "LifecycleGate",
    "OwnedTask",
    "OwnerState",
    "ReservationState",
    "RuntimeSupervisor",
    "SurvivorCapacityError",
    "SurvivorRegistry",
    "aclose_quietly",
    "checkpoint_pending_cancellation",
    "hard_timeout",
    "shielded_cleanup",
    "start_owned",
]

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class ReservationState(StrEnum):
    """Exhaustive states for one root-and-runtime capacity reservation."""

    RESERVED = "reserved"
    ACTIVE = "active"
    PARKED = "parked"
    RELEASED = "released"


class OwnerState(StrEnum):
    """Observable lifecycle-owner state after admission closes."""

    OPEN = "open"
    CLOSED_WITH_SURVIVORS = "closed_with_survivors"
    CLOSED = "closed"


class HardTimeoutStatus(StrEnum):
    """Settlement selected by :func:`hard_timeout`."""

    COMPLETED = "completed"
    TIMED_OUT_PARKED = "timed_out_parked"


class SurvivorCapacityError(RuntimeError):
    """Raised when root or runtime survivor admission is exhausted."""

    def __init__(self, quota: str, capacity: int) -> None:
        self.quota = quota
        self.capacity = capacity
        super().__init__(f"{quota} survivor capacity {capacity} is exhausted")


@dataclass(frozen=True, slots=True)
class CleanupSettlement(Generic[_T]):
    """Result of cleanup joined despite caller cancellation requests."""

    result: _T | None
    error: BaseException | None
    cancellation_requests: int


@dataclass(frozen=True, slots=True)
class HardTimeoutOutcome:
    """Typed hard-timeout result; callers retain exception policy."""

    status: HardTimeoutStatus
    error: BaseException | None = None


@dataclass(slots=True)
class _Reservation:
    reservation_id: int
    root_id: str
    owner_id: str
    task_name: str
    state: ReservationState = ReservationState.RESERVED
    task: asyncio.Task[Any] | None = None


async def checkpoint_pending_cancellation(task: asyncio.Task[Any] | None = None) -> None:
    """Deliver a pending cancellation while ignoring a previously caught one."""
    if task is None:
        task = asyncio.current_task()
    if task is not None and task.cancelling():
        await asyncio.sleep(0)


class RuntimeSupervisor:
    """Runtime-wide strong anchor and aggregate survivor admission limit.

    Construct one supervisor for an application/event-loop runtime and pass it
    to every lifecycle-root registry. The supervisor retains tasks and stable
    string metadata, never lifecycle owner objects.
    """

    def __init__(self, *, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("RuntimeSupervisor capacity must be positive")
        self.capacity = capacity
        self._reservations: dict[int, _Reservation] = {}
        self._next_reservation_id = 1
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def active_count(self) -> int:
        return len(self._reservations)

    @property
    def survivor_count(self) -> int:
        return sum(r.state is ReservationState.PARKED for r in self._reservations.values())

    def _reserve(self, *, root_id: str, owner_id: str, task_name: str) -> _Reservation:
        self._bind_running_loop()
        if self.active_count >= self.capacity:
            raise SurvivorCapacityError("runtime", self.capacity)
        reservation = _Reservation(
            reservation_id=self._next_reservation_id,
            root_id=root_id,
            owner_id=owner_id,
            task_name=task_name,
        )
        self._next_reservation_id += 1
        self._reservations[reservation.reservation_id] = reservation
        return reservation

    def _activate(self, reservation: _Reservation, task: asyncio.Task[Any]) -> None:
        self._require_state(reservation, ReservationState.RESERVED)
        reservation.task = task
        reservation.state = ReservationState.ACTIVE

    def _park(self, reservation: _Reservation) -> None:
        self._require_state(reservation, ReservationState.ACTIVE)
        reservation.state = ReservationState.PARKED

    def _release(self, reservation: _Reservation) -> None:
        if reservation.state is ReservationState.RELEASED:
            return
        reservation.state = ReservationState.RELEASED
        self._reservations.pop(reservation.reservation_id, None)

    def _bind_running_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("RuntimeSupervisor cannot span event loops")

    @staticmethod
    def _require_state(reservation: _Reservation, expected: ReservationState) -> None:
        if reservation.state is not expected:
            raise RuntimeError(
                f"Reservation {reservation.reservation_id} is {reservation.state}, "
                f"expected {expected}"
            )


class SurvivorRegistry:
    """Lifecycle-root quota sharing one runtime supervisor with other roots."""

    def __init__(
        self,
        *,
        supervisor: RuntimeSupervisor,
        root_id: str,
        capacity: int,
    ) -> None:
        if not root_id:
            raise ValueError("SurvivorRegistry root_id must be non-empty")
        if capacity < 1:
            raise ValueError("SurvivorRegistry capacity must be positive")
        self.supervisor = supervisor
        self.root_id = root_id
        self.capacity = capacity
        self._reservations: dict[int, _Reservation] = {}
        self._owned: dict[int, OwnedTask[Any]] = {}
        self._owner_states: dict[str, OwnerState] = {}

    @property
    def active_count(self) -> int:
        return len(self._reservations)

    def owner_state(self, owner_id: str) -> OwnerState:
        return self._owner_states.get(owner_id, OwnerState.OPEN)

    def close_owner(self, owner_id: str) -> OwnerState:
        """Close admission and report whether work remains for *owner_id*."""
        self._validate_label("owner_id", owner_id)
        has_work = any(item.owner_id == owner_id for item in self._reservations.values())
        state = OwnerState.CLOSED_WITH_SURVIVORS if has_work else OwnerState.CLOSED
        self._owner_states[owner_id] = state
        return state

    def forget_closed_owner(self, owner_id: str) -> bool:
        """Drop settled owner metadata after its lifecycle scope is pruned."""
        self._validate_label("owner_id", owner_id)
        if self.owner_state(owner_id) is not OwnerState.CLOSED:
            return False
        if any(item.owner_id == owner_id for item in self._reservations.values()):
            return False
        self._owner_states.pop(owner_id, None)
        return True

    def has_survivors(self, owner_id: str) -> bool:
        """Whether *owner_id* still has a task parked past its deadline."""
        return any(
            item.state is ReservationState.PARKED and item.owner_id == owner_id
            for item in self._reservations.values()
        )

    def owned_tasks(self, owner_id: str | None = None) -> tuple[OwnedTask[Any], ...]:
        """Return retained handles so a closed owner may retry escalation."""
        return tuple(
            owned
            for owned in self._owned.values()
            if owner_id is None or owned.owner_id == owner_id
        )

    def _reserve(self, *, owner_id: str, task_name: str) -> _Reservation:
        self._validate_label("owner_id", owner_id)
        self._validate_label("task_name", task_name)
        if self.owner_state(owner_id) is not OwnerState.OPEN:
            raise RuntimeError(f"Lifecycle owner {owner_id!r} is closed")
        # A task can be done before its callback gave the reservation back.
        for owned in self.owned_tasks():
            owned._settle()
        if self.active_count >= self.capacity:
            raise SurvivorCapacityError("root", self.capacity)
        reservation = self.supervisor._reserve(
            root_id=self.root_id,
            owner_id=owner_id,
            task_name=task_name,
        )
        self._reservations[reservation.reservation_id] = reservation
        return reservation

    def _activate(self, reservation: _Reservation, owned: OwnedTask[Any]) -> None:
        self._owned[reservation.reservation_id] = owned
        self.supervisor._activate(reservation, owned.task)

    def _park(self, reservation: _Reservation) -> None:
        self.supervisor._park(reservation)
        self._owner_states[reservation.owner_id] = OwnerState.CLOSED_WITH_SURVIVORS

    def _release(self, reservation: _Reservation) -> None:
        if reservation.state is ReservationState.RELEASED:
            return
        owner_id = reservation.owner_id
        self._reservations.pop(reservation.reservation_id, None)
        self._owned.pop(reservation.reservation_id, None)
        self.supervisor._release(reservation)
        if self.owner_state(owner_id) is OwnerState.CLOSED_WITH_SURVIVORS and not any(
            item.owner_id == owner_id for item in self._reservations.values()
        ):
            self._owner_states[owner_id] = OwnerState.CLOSED

    @staticmethod
    def _validate_label(label: str, value: str) -> None:
        if not value:
            raise ValueError(f"{label} must be non-empty")


class OwnedTask(Generic[_T]):
    """A task whose capacity reservation existed before it was spawned."""

    def __init__(
        self,
        task: asyncio.Task[_T],
        *,
        registry: SurvivorRegistry,
        reservation: _Reservation,
    ) -> None:
        self.task = task
        self.registry = registry
        self._reservation = reservation

    @property
    def state(self) -> ReservationState:
        return self._reservation.state

    @property
    def owner_id(self) -> str:
        return self._reservation.owner_id

    @property
    def task_name(self) -> str:
        return self._reservation.task_name

    def cancel(self) -> bool:
        return self.task.cancel()

    def park(self) -> bool:
        """Park once, retaining both quotas until eventual settlement."""
        if self.task.done():
            self._settle()
            return False
        if self.state in (ReservationState.PARKED, ReservationState.RELEASED):
            return False
        if self.state is not ReservationState.ACTIVE:
            raise RuntimeError(f"Cannot park reservation in state {self.state}")
        self.registry._park(self._reservation)
        return True

    def _on_done(self, _task: asyncio.Task[Any]) -> None:
        self._settle()

    def _settle(self) -> None:
        if self.state is ReservationState.RELEASED or not self.task.done():
            return
        _task_exception(self.task)
        self.registry._release(self._reservation)


class LifecycleGate:
    """Serialize a component's start and stop, and recognise re-entrant calls.

    Startup and teardown run callbacks, and a callback may call a lifecycle
    method again on the task that already holds the gate. Waiting for the lock
    there would deadlock, so repeating the action in progress is a no-op and
    the opposite action raises :class:`RuntimeError`.
    """

    def __init__(self, component: str) -> None:
        self._component = component
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        self._action: str | None = None

    @contextlib.asynccontextmanager
    async def enter(self, action: str) -> AsyncIterator[bool]:
        """Hold the gate for *action*; yield ``False`` if this task is already in it."""
        current = asyncio.current_task()
        if current is not None and self._owner is current:
            if self._action != action:
                raise RuntimeError(
                    f"{self._component}.{action}() cannot run during {self._action}()"
                )
            yield False
            return
        async with self._lock:
            self._owner = current
            self._action = action
            try:
                yield True
            finally:
                self._owner = None
                self._action = None


async def start_owned(
    factory: Callable[[], Coroutine[Any, Any, _T]],
    *,
    registry: SurvivorRegistry,
    owner_id: str,
    task_name: str,
) -> OwnedTask[_T]:
    """Reserve both quotas, then invoke and schedule a parkable task factory."""
    if inspect.iscoroutine(factory):
        cast(Coroutine[Any, Any, Any], factory).close()
        raise TypeError("start_owned requires a factory, not a bare coroutine")
    if not callable(factory):
        raise TypeError("start_owned factory must be callable")

    current = asyncio.current_task()
    await checkpoint_pending_cancellation(current)
    reservation = registry._reserve(owner_id=owner_id, task_name=task_name)
    try:
        coroutine = factory()
        if isinstance(coroutine, asyncio.Future):
            raise TypeError("start_owned cannot adopt an already-running task or future")
        if not inspect.iscoroutine(coroutine):
            raise TypeError("start_owned factory must return a coroutine")
        try:
            task = asyncio.create_task(coroutine, name=task_name)
        except BaseException:
            coroutine.close()
            raise
    except BaseException:
        registry._release(reservation)
        raise

    owned = OwnedTask(task, registry=registry, reservation=reservation)
    registry._activate(reservation, owned)
    task.add_done_callback(owned._on_done)
    try:
        # A factory may synchronously request caller cancellation while still
        # returning a coroutine. Never hand that newly-created task to a
        # cancelled caller without first retaining it as an owned survivor.
        await checkpoint_pending_cancellation(current)
    except asyncio.CancelledError:
        task.cancel()
        owned.park()
        raise
    return owned


async def hard_timeout(owned: OwnedTask[Any], deadline: float) -> HardTimeoutOutcome:
    """Wait to an absolute loop deadline, then cancel and park unfinished work."""
    current = await _checkpoint_or_park_on_cancel(owned)
    cancellation_requests = current.cancelling() if current is not None else 0
    loop = asyncio.get_running_loop()

    try:
        if not owned.task.done():
            remaining = max(deadline - loop.time(), 0.0)
            done, _pending = await asyncio.wait({owned.task}, timeout=remaining)
            if owned.task not in done:
                owned.task.cancel()
                owned.park()
                return HardTimeoutOutcome(HardTimeoutStatus.TIMED_OUT_PARKED)
    except asyncio.CancelledError:
        if current is not None and current.cancelling() > cancellation_requests:
            if not owned.task.done():
                owned.task.cancel()
            owned.park()
        raise

    owned._settle()
    error = _task_exception(owned.task)
    await _checkpoint_or_park_on_cancel(owned, current=current)
    return HardTimeoutOutcome(HardTimeoutStatus.COMPLETED, error)


async def shielded_cleanup(  # noqa: C901 - cancellation loop is intentionally explicit
    factory: Callable[[], Coroutine[Any, Any, _T]],
) -> CleanupSettlement[_T]:
    """Join cleanup to settlement while recording caller cancellation requests."""
    if inspect.iscoroutine(factory):
        cast(Coroutine[Any, Any, Any], factory).close()
        return CleanupSettlement(
            result=None,
            error=TypeError("shielded_cleanup requires a factory, not a bare coroutine"),
            cancellation_requests=0,
        )
    if not callable(factory):
        return CleanupSettlement(
            result=None,
            error=TypeError("shielded_cleanup factory must be callable"),
            cancellation_requests=0,
        )
    try:
        coroutine = factory()
        if not inspect.iscoroutine(coroutine):
            raise TypeError("shielded_cleanup factory must return a coroutine")
        try:
            task = asyncio.create_task(coroutine)
        except BaseException:
            coroutine.close()
            raise
    except BaseException as exc:  # settlement carries cancellation too
        return CleanupSettlement(result=None, error=exc, cancellation_requests=0)

    current = asyncio.current_task()
    cancellation_requests = 0
    last_seen = current.cancelling() if current is not None else 0
    try:
        await checkpoint_pending_cancellation(current)
    except asyncio.CancelledError:
        cancellation_requests += 1
        last_seen = current.cancelling() if current is not None else last_seen

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            count = current.cancelling() if current is not None else last_seen
            if count <= last_seen:
                break
            cancellation_requests += count - last_seen
            last_seen = count
        except BaseException:  # inspect the task after the join loop
            break

    try:
        await checkpoint_pending_cancellation(current)
    except asyncio.CancelledError:
        count = current.cancelling() if current is not None else last_seen + 1
        cancellation_requests += max(count - last_seen, 1)

    error = _task_exception(task)
    if error is not None:
        return CleanupSettlement(
            result=None,
            error=error,
            cancellation_requests=cancellation_requests,
        )
    return CleanupSettlement(
        result=task.result(),
        error=None,
        cancellation_requests=cancellation_requests,
    )


async def _checkpoint_or_park_on_cancel(
    owned: OwnedTask[Any],
    *,
    current: asyncio.Task[Any] | None = None,
) -> asyncio.Task[Any] | None:
    if current is None:
        current = asyncio.current_task()
    try:
        await checkpoint_pending_cancellation(current)
    except asyncio.CancelledError:
        if not owned.task.done():
            owned.task.cancel()
        owned.park()
        raise
    return current


def _task_exception(task: asyncio.Task[Any]) -> BaseException | None:
    if not task.done():
        return None
    if task.cancelled():
        return asyncio.CancelledError()
    try:
        return task.exception()
    except asyncio.CancelledError as exc:  # pragma: no cover - guarded by cancelled()
        return exc


async def aclose_quietly(agen: Any) -> None:
    """Close an async generator/iterator, swallowing teardown errors.

    ``async for`` does not forward an early consumer ``aclose()``
    (barge-in ``GeneratorExit``) into a delegated sub-generator, so a
    bridge that yields from ``self._drive_stream(...)`` must close it
    explicitly to run its ``BaseException`` cleanup synchronously — before
    a follow-up ``apply_interruption()``.  A no-op once the generator is
    already exhausted/closed.
    """
    aclose = getattr(agen, "aclose", None)
    if aclose is not None:
        with contextlib.suppress(Exception):
            await aclose()
