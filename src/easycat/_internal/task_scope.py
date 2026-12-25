"""Who owns each background task, and how it ends when its owner stops.

:class:`BackgroundTaskScope` is for a component with a plain ``stop()``: it cancels.
:class:`RuntimeScope` is for a session or a server: a tree of scopes with an async
``close()`` that lets each group of tasks finish, cancels it, or gives up on it in time.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from threading import Lock
from typing import Any, Protocol, Self, TypeVar, runtime_checkable

from easycat._internal.concurrency import (
    OwnedTask,
    RuntimeSupervisor,
    SurvivorRegistry,
    checkpoint_pending_cancellation,
    start_owned,
)
from easycat._internal.task_cohort import (
    DEFAULT_RUNTIME_TASK_POLICY,
    CohortDrain,
    RuntimeCohortSignal,
    RuntimeTaskAction,
    RuntimeTaskPolicy,
    TaskMember,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class RuntimeResultStatus(StrEnum):
    """How a finalizer attempt ended."""

    COMPLETED = "completed"
    CANCELLED = "cancelled"
    RAISED = "raised"


@dataclass(frozen=True, slots=True)
class RuntimeTerminalResult:
    """The value or error of one attempt to run a finalizer."""

    owner_id: str
    name: str
    status: RuntimeResultStatus
    value: Any | None = None
    error: BaseException | None = None

    def unwrap(self) -> Any:
        """Return the value or re-raise the retained terminal error."""
        if self.error is not None:
            raise self.error
        return self.value


class BackgroundTaskScope:
    """Hold the background tasks of a component whose ``stop()`` is not async.

    A task that ends leaves the scope by itself, and its error is logged.
    """

    def __init__(self, *, name: str = "background") -> None:
        if not name:
            raise ValueError("BackgroundTaskScope name must be non-empty")
        self._name = name
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    def create_task(
        self,
        name: str,
        coro: Coroutine[Any, Any, _T],
        *,
        replace: bool = False,
        log_errors: bool = True,
    ) -> asyncio.Task[_T]:
        """Start a named task; ``replace=True`` cancels the one that has the name.

        Pass ``log_errors=False`` when the caller handles the error of the task itself.
        """
        if not name:
            coro.close()
            raise ValueError("BackgroundTaskScope task name must be non-empty")

        existing = self._tasks.get(name)
        if existing is not None and not existing.done():
            if not replace:
                coro.close()
                raise RuntimeError(f"Background task {name!r} is already active")
            self.cancel(name)

        try:
            task = asyncio.create_task(coro, name=name)
        except BaseException:
            coro.close()
            raise
        self._tasks[name] = task
        task.add_done_callback(partial(self._on_done, name, log_errors))
        return task

    def active(self, name: str) -> bool:
        """Return whether *name* currently maps to an unfinished task."""
        task = self._tasks.get(name)
        return task is not None and not task.done()

    def tasks(self) -> tuple[asyncio.Task[Any], ...]:
        """Return the tasks that are still owned by this scope."""
        return tuple(task for task in self._tasks.values() if not task.done())

    @property
    def empty(self) -> bool:
        """Whether the scope owns no unfinished tasks."""
        return not self.tasks()

    def cancel(self, name: str | None = None) -> tuple[asyncio.Task[Any], ...]:
        """Cancel one named task, or every task, and let go of it.

        The task that calls this is not cancelled: it may be stopping its own owner.
        """
        if name is None:
            tasks = tuple(self._tasks.values())
            self._tasks.clear()
        else:
            task = self._tasks.pop(name, None)
            tasks = () if task is None else (task,)

        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task in tasks:
            if task is not current and not task.done():
                task.cancel()
        return tasks

    def _on_done(
        self,
        name: str,
        log_errors: bool,
        task: asyncio.Task[Any],
    ) -> None:
        if self._tasks.get(name) is task:
            self._tasks.pop(name, None)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            if log_errors:
                logger.exception("Background task %r failed", name)


@runtime_checkable
class JournalSink(Protocol):
    """What :func:`journal_task` writes to: the session's ``SessionJournalSink``."""

    def current_turn_id(self, turn_id: str | None = ...) -> str | None:
        """Resolve the turn id to record, defaulting to the active turn."""
        ...

    def append_record(
        self,
        *,
        name: str,
        turn_id: str | None = ...,
        data: dict[str, Any] | None = ...,
    ) -> int | None:
        """Append a journal record."""
        ...


def journal_task(
    task: asyncio.Task[Any],
    *,
    name: str,
    journal_sink: JournalSink,
    turn_id: str | None = None,
) -> None:
    """Record that *task* is scheduled, and later whether it completed, was cancelled or raised.

    *name* must mean the same in every session: a bundle reader follows the task by it.
    """
    # The task may end after the next turn has started, so take the turn id now.
    turn_id = journal_sink.current_turn_id(turn_id)
    journal_sink.append_record(name="task_scheduled", turn_id=turn_id, data={"task_name": name})

    def _record_end(ended: asyncio.Task[Any]) -> None:
        data = {"task_name": name}
        if ended.cancelled():
            journal_sink.append_record(name="task_cancelled", turn_id=turn_id, data=data)
        elif (error := ended.exception()) is None:
            journal_sink.append_record(name="task_completed", turn_id=turn_id, data=data)
        else:
            data["exc_type"] = type(error).__name__
            journal_sink.append_record(name="task_raised", turn_id=turn_id, data=data)

    task.add_done_callback(_record_end)


class RuntimeScopeState(StrEnum):
    """Observable lifecycle state for a runtime scope."""

    OPEN = "open"
    CLOSING = "closing"
    CLOSED_WITH_SURVIVORS = "closed_with_survivors"
    CLOSED = "closed"


@dataclass(slots=True)
class _RuntimeFinalizerNode:
    scope: RuntimeScope
    name: str
    factory: Callable[[], Coroutine[Any, Any, Any]]
    task: asyncio.Task[Any] | None = None
    retained_task: asyncio.Task[Any] | None = None
    retained_result: RuntimeTerminalResult | None = None
    completed: bool = False


def _finalizer_result(
    node: _RuntimeFinalizerNode, task: asyncio.Task[Any]
) -> RuntimeTerminalResult:
    status = RuntimeResultStatus.COMPLETED
    value: Any = None
    error: BaseException | None = None
    try:
        value = task.result()
    except asyncio.CancelledError as exc:
        status, error = RuntimeResultStatus.CANCELLED, exc
    except BaseException as exc:  # noqa: BLE001 - the caller of the finalizer re-raises it
        status, error = RuntimeResultStatus.RAISED, exc
    return RuntimeTerminalResult(
        owner_id=node.scope.owner_id, name=node.name, status=status, value=value, error=error
    )


class RuntimeScope:
    """A tree of named tasks that closes as one.

    :meth:`create_root` makes a root that can leave a stuck task behind (see
    :meth:`start_owned_task`), and :meth:`create_child` a branch that shares the root's
    :class:`SurvivorRegistry`. A plain ``RuntimeScope()`` only tracks and drains tasks.
    """

    def __init__(
        self,
        *,
        name: str = "runtime",
        parent: RuntimeScope | None = None,
        survivor_registry: SurvivorRegistry | None = None,
        default_policy: RuntimeTaskPolicy = DEFAULT_RUNTIME_TASK_POLICY,
    ) -> None:
        if not name:
            raise ValueError("RuntimeScope name must be non-empty")
        if parent is not None and survivor_registry is not parent.survivor_registry:
            raise ValueError("Child RuntimeScope must share its parent's survivor registry")
        self._name = name
        self._parent = parent
        self._root = self if parent is None else parent.root
        self._survivor_registry = survivor_registry
        self._default_policy = default_policy
        self._owner_id = name if parent is None else f"{parent.owner_id}/{name}"
        self._children: dict[str, RuntimeScope] = {}
        self._tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._members: dict[asyncio.Task[Any], TaskMember] = {}
        self._finalizers: dict[str, _RuntimeFinalizerNode] = {}
        self._terminal_results: list[RuntimeTerminalResult] = []
        self._state = RuntimeScopeState.OPEN
        self._state_lock = Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._close_task: asyncio.Task[RuntimeScopeState] | None = None
        self._close_force = False
        self._close_joiners: set[asyncio.Task[Any]] = set()

    @classmethod
    def create_root(
        cls,
        *,
        name: str,
        root_id: str,
        supervisor: RuntimeSupervisor,
        survivor_capacity: int,
        default_policy: RuntimeTaskPolicy = DEFAULT_RUNTIME_TASK_POLICY,
    ) -> Self:
        """Create an explicitly attached lifecycle root."""
        registry = SurvivorRegistry(
            supervisor=supervisor,
            root_id=root_id,
            capacity=survivor_capacity,
        )
        return cls(
            name=name,
            survivor_registry=registry,
            default_policy=default_policy,
        )

    @property
    def name(self) -> str:
        """Stable name within the parent scope."""
        return self._name

    @property
    def owner_id(self) -> str:
        """Stable hierarchy-qualified owner label used by the registry."""
        return self._owner_id

    @property
    def parent(self) -> RuntimeScope | None:
        """Parent scope, or ``None`` for a lifecycle root."""
        return self._parent

    @property
    def root(self) -> RuntimeScope:
        """Lifecycle root shared by this scope and all descendants."""
        return self._root

    @property
    def survivor_registry(self) -> SurvivorRegistry | None:
        """Root registry shared by attached descendants."""
        return self._survivor_registry

    @property
    def state(self) -> RuntimeScopeState:
        """Current admission and settlement state."""
        with self._state_lock:
            return self._state

    def children(self) -> tuple[RuntimeScope, ...]:
        """Return directly registered child scopes in creation order."""
        return tuple(self._children.values())

    def add_finalizer(
        self,
        name: str,
        factory: Callable[[], Coroutine[Any, Any, Any]],
    ) -> None:
        """Register one ordered async finalizer without invoking its factory."""
        if inspect.iscoroutine(factory):
            factory.close()
            raise TypeError("RuntimeScope finalizer requires a factory")
        if not callable(factory):
            raise TypeError("RuntimeScope finalizer factory must be callable")
        if not name:
            raise ValueError("RuntimeScope finalizer name must be non-empty")
        self._require_open()
        if self.root._finalizer_named(name) is not None:
            raise RuntimeError(f"RuntimeScope finalizer {name!r} already exists")
        if name in self.root._policy_cohort_names():
            raise RuntimeError(f"RuntimeScope finalizer {name!r} collides with a task cohort")
        self._finalizers[name] = _RuntimeFinalizerNode(
            scope=self,
            name=name,
            factory=factory,
        )

    def _move_finalizer_to(self, name: str, target: RuntimeScope) -> None:
        """Move an unstarted finalizer between open lifecycle roots."""
        self._require_open()
        target._require_open()
        node = self._finalizers.get(name)
        if node is None:
            raise ValueError(f"RuntimeScope finalizer {name!r} is not registered")
        if node.task is not None or node.retained_task is not None or node.completed:
            raise RuntimeError(f"RuntimeScope finalizer {name!r} has already started")
        if target.root._finalizer_named(name) is not None:
            raise RuntimeError(f"RuntimeScope finalizer {name!r} already exists")
        if name in target.root._policy_cohort_names():
            raise RuntimeError(f"RuntimeScope finalizer {name!r} collides with a task cohort")
        self._finalizers.pop(name)
        node.scope = target
        target._finalizers[name] = node

    async def run_finalizer(self, name: str) -> None:
        """Run one finalizer now, while the scope stays open.

        Callers at the same time join one attempt. After a success nothing runs it again;
        after a failure the next call, or :meth:`close`, tries again.
        """
        if not name:
            raise ValueError("RuntimeScope finalizer name must be non-empty")
        self.root._require_open()
        node = self.root._finalizer_named(name)
        if node is None:
            raise ValueError(f"RuntimeScope finalizer {name!r} is not registered")
        await self.root._run_finalizer(node)

    def terminal_results(self, name: str | None = None) -> tuple[RuntimeTerminalResult, ...]:
        """Return the results of the finalizers that ran in this subtree."""
        return tuple(
            result
            for scope in self._scope_tree()
            for result in scope._terminal_results
            if name is None or result.name == name
        )

    def create_child(
        self,
        name: str,
        *,
        default_policy: RuntimeTaskPolicy | None = None,
    ) -> RuntimeScope:
        """Create and register one named child under this lifecycle."""
        if self._survivor_registry is None:
            raise RuntimeError("Child scopes require an explicitly attached lifecycle root")
        if not name:
            raise ValueError("RuntimeScope child name must be non-empty")
        with self._state_lock:
            self._require_open_locked()
            if name in self._children:
                raise RuntimeError(f"RuntimeScope child {name!r} already exists")
            child = RuntimeScope(
                name=name,
                parent=self,
                survivor_registry=self._survivor_registry,
                default_policy=default_policy or self._default_policy,
            )
            self._children[name] = child
        return child

    def prune_empty_child(self, child: RuntimeScope) -> bool:
        """Close *child* and unlink it if nothing is left in it.

        On ``False`` the child stays linked but closed to new tasks, so this is not a way
        to ask whether it is empty.
        """
        if child.parent is not self:
            raise ValueError("RuntimeScope child does not belong to this parent")
        child._close_admission_recursive()
        if (
            child.tasks()
            or child.children()
            or child._pending_finalizer_names()
            or child.terminal_results()
        ):
            return False
        with self._state_lock:
            if self._children.get(child.name) is not child:
                return False
            self._children.pop(child.name)
        child._mark_terminal_recursive()
        registry = child.survivor_registry
        if registry is not None:
            registry.forget_closed_owner(child.owner_id)
        return True

    async def start_owned_task(
        self,
        name: str,
        factory: Callable[[], Coroutine[Any, Any, _T]],
        *,
        task_name: str | None = None,
        policy: RuntimeTaskPolicy | None = None,
    ) -> asyncio.Task[_T]:
        """Reserve capacity, start a task, and retain it in this scope."""
        if not name:
            raise ValueError("RuntimeScope task name must be non-empty")
        self._bind_running_loop()
        selected_policy = policy or self._default_policy
        self._validate_policy_cohorts(selected_policy)
        self._require_open()
        registry = self._survivor_registry
        if registry is None:
            raise RuntimeError("Owned tasks require an explicitly attached lifecycle root")
        label = task_name or name
        if not label:
            raise ValueError("RuntimeScope task name must be non-empty")
        try:
            owned = await start_owned(
                factory,
                registry=registry,
                owner_id=self._owner_id,
                task_name=label,
            )
        except BaseException:
            # A cancellation can arrive after the task was created and parked but before
            # its handle came back, so take the task over from the registry.
            self._adopt_registry_tasks(
                name,
                task_name=label,
                policy=selected_policy,
            )
            raise
        return self._track_task(
            name,
            owned.task,
            policy=selected_policy,
            owned=owned,
        )

    def create_task(
        self,
        name: str,
        coro: Coroutine[Any, Any, _T],
        *,
        task_name: str | None = None,
        policy: RuntimeTaskPolicy | None = None,
    ) -> asyncio.Task[_T]:
        """Create and track a named task."""
        self._validate_new_task_name(name, coro)
        selected_policy = policy or self._default_policy
        try:
            self._bind_running_loop()
            self._validate_policy_cohorts(selected_policy)
            self._validate_raw_task_policy(selected_policy)
            self._require_open()
            task = asyncio.create_task(coro, name=task_name or name)
        except BaseException:
            coro.close()
            raise
        return self._track_task(
            name,
            task,
            policy=selected_policy,
        )

    def create_awaitable_task(
        self,
        name: str,
        awaitable: Awaitable[_T],
        *,
        task_name: str | None = None,
        policy: RuntimeTaskPolicy | None = None,
    ) -> asyncio.Task[_T]:
        """Create and track a task for an awaitable that is not a coroutine.

        ``__anext__`` of an async generator returns one: ``asyncio.create_task`` refuses it.
        """
        close = getattr(awaitable, "close", None)
        if not name:
            if callable(close):
                close()
            raise ValueError("RuntimeScope task name must be non-empty")
        if isinstance(awaitable, asyncio.Future) or not inspect.isawaitable(awaitable):
            if callable(close):
                close()
            raise TypeError("create_awaitable_task requires an unstarted non-Future awaitable")
        selected_policy = policy or self._default_policy
        try:
            self._bind_running_loop()
            self._validate_policy_cohorts(selected_policy)
            self._validate_raw_task_policy(selected_policy)
            self._require_open()
            task = asyncio.ensure_future(awaitable)
            if not isinstance(task, asyncio.Task):  # pragma: no cover - Future rejected above
                raise TypeError("Awaitable did not produce an asyncio Task")
            task.set_name(task_name or name)
        except BaseException:
            if callable(close):
                close()
            raise
        return self._track_task(
            name,
            task,
            policy=selected_policy,
        )

    def create_journaled_task(
        self,
        coro: Coroutine[Any, Any, _T],
        *,
        name: str,
        journal_sink: JournalSink,
        turn_id: str | None = None,
        policy: RuntimeTaskPolicy | None = None,
    ) -> asyncio.Task[_T]:
        """Create a tracked task whose life the journal records, see :func:`journal_task`."""
        try:
            task = self.create_task(name, coro, policy=policy)
        except BaseException:
            if self.state is not RuntimeScopeState.OPEN:
                try:
                    journal_sink.append_record(
                        name="task_rejected",
                        turn_id=journal_sink.current_turn_id(turn_id),
                        data={"task_name": name, "reason": "scope_closed"},
                    )
                except Exception:
                    logger.exception("Failed to journal rejected runtime task %r", name)
            raise
        try:
            journal_task(task, name=name, journal_sink=journal_sink, turn_id=turn_id)
        except BaseException:
            # The caller never gets this task, so end it here.
            self._discard_task(task)
            task.cancel()
            task.add_done_callback(self.log_task_exception)
            raise
        return task

    @staticmethod
    def log_task_exception(task: asyncio.Task[object]) -> None:
        """Done-callback that logs the traceback of a task that nobody awaits."""
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Background task failed")

    def add_task(
        self,
        name: str,
        task: asyncio.Task[_T],
        *,
        policy: RuntimeTaskPolicy | None = None,
    ) -> asyncio.Task[_T]:
        """Track a task that exists already under *name*, which other tasks may share."""
        if not name:
            raise ValueError("RuntimeScope task name must be non-empty")
        self._bind_running_loop()
        selected_policy = policy or self._default_policy
        self._validate_policy_cohorts(selected_policy)
        self._validate_raw_task_policy(selected_policy)
        self._require_open()
        return self._track_task(
            name,
            task,
            policy=selected_policy,
        )

    def tasks(self, name: str | None = None) -> tuple[asyncio.Task[Any], ...]:
        """Return tracked tasks in this scope and its descendants."""
        if name is not None:
            own = tuple(self._tasks.get(name, ()))
        else:
            own = tuple(task for tasks in self._tasks.values() for task in tasks)
        return (*own, *(task for child in self._children.values() for task in child.tasks(name)))

    @property
    def empty(self) -> bool:
        """Whether the scope has no pending tracked tasks."""
        return not self.tasks()

    def cohorts(self, *, force: bool) -> tuple[str, ...]:
        """Return selected cohort names in stable member-registration order."""
        names: list[str] = []
        for member in self._task_members():
            cohort = member.policy.for_mode(force=force).cohort
            if cohort not in names:
                names.append(cohort)
        return tuple(names)

    def signal_cohort(
        self,
        cohort: str,
        *,
        force: bool,
        _exclude_tasks: set[asyncio.Task[Any]] | None = None,
    ) -> RuntimeCohortSignal:
        """Synchronously signal every selected member before any is awaited."""
        if not cohort:
            raise ValueError("Runtime cohort name must be non-empty")
        loop = self._bind_running_loop()
        members = tuple(
            member
            for member in self._task_members()
            if member.policy.for_mode(force=force).cohort == cohort
        )
        if _exclude_tasks:
            for member in members:
                if member.task in _exclude_tasks:
                    member.scope._discard_task(member.task)
            members = tuple(member for member in members if member.task not in _exclude_tasks)

        for member in members:
            selected = member.policy.for_mode(force=force)
            if selected.task_action is RuntimeTaskAction.CANCEL and not member.task.done():
                member.task.cancel()

        return RuntimeCohortSignal(
            cohort=cohort,
            force=force,
            tasks=tuple(member.task for member in members),
            _root=self,
            _started_at=loop.time(),
            _members=members,
        )

    async def drain_cohort(
        self,
        cohort: str | RuntimeCohortSignal,
        *,
        force: bool = False,
    ) -> None:
        """Wait for the tasks of a cohort to end, with the deadlines of their policies.

        Pass what :meth:`signal_cohort` returned, or a name to signal and drain in one step.
        """
        signal = self.signal_cohort(cohort, force=force) if isinstance(cohort, str) else cohort
        if signal._root is not self:
            raise ValueError("Runtime cohort signal belongs to a different scope")
        await CohortDrain(signal).run()

    async def close(
        self,
        *,
        force: bool = False,
        phases: tuple[str, ...] | None = None,
        supersede_timeout: float | None = None,
    ) -> RuntimeScopeState:
        """Refuse new tasks, then end cohorts and run finalizers in the order of *phases*.

        A forced close takes over from a graceful one that is still running, and gives it
        ``supersede_timeout`` seconds to unwind (``None``: as long as it needs).
        """
        if supersede_timeout is not None and supersede_timeout < 0:
            raise ValueError("supersede_timeout must be non-negative")
        self._bind_running_loop()
        if self.state is RuntimeScopeState.CLOSED:
            return RuntimeScopeState.CLOSED
        current = asyncio.current_task()
        if current is None:  # pragma: no cover - close always runs in a task
            raise RuntimeError("RuntimeScope.close() requires a running task")
        self._close_joiners.add(current)
        self._close_admission_recursive()

        try:
            while True:
                if self.state is RuntimeScopeState.CLOSED:
                    return RuntimeScopeState.CLOSED
                active = self._select_close_controller(
                    force=force,
                    phases=phases,
                    supersede_timeout=supersede_timeout,
                )

                cancellation_requests = current.cancelling()
                try:
                    return await asyncio.shield(active)
                except asyncio.CancelledError as exc:
                    self._require_superseded_controller(
                        active,
                        current=current,
                        cancellation_requests=cancellation_requests,
                        error=exc,
                    )
                    # A forced close replaced the one this caller waited for: join it.
                    continue
        finally:
            self._close_joiners.discard(current)

    def _require_superseded_controller(
        self,
        active: asyncio.Task[RuntimeScopeState],
        *,
        current: asyncio.Task[Any],
        cancellation_requests: int,
        error: asyncio.CancelledError,
    ) -> None:
        if current.cancelling() > cancellation_requests:
            raise error
        if active is self._close_task:
            # A member was cancelled, no forced close took over: there is none to join.
            raise error

    def _select_close_controller(
        self,
        *,
        force: bool,
        phases: tuple[str, ...] | None,
        supersede_timeout: float | None,
    ) -> asyncio.Task[RuntimeScopeState]:
        active = self._close_task
        if active is None or active.done():
            replacement = asyncio.create_task(
                self._run_close(
                    force=force,
                    phases=phases,
                    superseded=None,
                    supersede_timeout=supersede_timeout,
                ),
                name=f"{self.owner_id}:close:{'force' if force else 'graceful'}",
            )
            replacement.add_done_callback(self._observe_close_controller)
            self._close_task = replacement
            self._close_force = force
            return replacement
        if not force or self._close_force:
            return active

        replacement = asyncio.create_task(
            self._run_close(
                force=True,
                phases=phases,
                superseded=active,
                supersede_timeout=supersede_timeout,
            ),
            name=f"{self.owner_id}:close:force",
        )
        replacement.add_done_callback(self._observe_close_controller)
        self._close_task = replacement
        self._close_force = True
        active.cancel()
        return replacement

    def cancel(self, name: str | None = None) -> tuple[asyncio.Task[Any], ...]:
        """Cancel the unfinished tasks and return all tasks of *name*, or of the scope.

        The task that calls this is let go, not cancelled: an event callback may be
        stopping its own owner.
        """
        tasks = self.tasks(name)
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task in tasks:
            if task is current:
                self._discard_task(task)
            elif not task.done():
                task.cancel()
        return tasks

    async def drain(
        self,
        name: str | None = None,
        *,
        cancel: bool = False,
        suppress_errors: bool = False,
    ) -> None:
        """Wait for every task to end, then raise the first error, if any.

        ``cancel=True`` cancels them first and ignores how they end; ``suppress_errors=True``
        only ignores how they end. A cancellation of the caller always comes through.
        """
        tasks = self.cancel(name) if cancel else self.tasks(name)
        current = asyncio.current_task()
        pending: BaseException | None = None

        for task in tasks:
            if task is current:
                continue
            # A cancellation that is pending raises here; one that was caught before does
            # not, but it still counts in cancelling(), so take that count as the baseline.
            await checkpoint_pending_cancellation(current)
            cancellation_requests = current.cancelling() if current is not None else 0
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError as exc:
                if current is not None and current.cancelling() > cancellation_requests:
                    raise
                if not cancel and not suppress_errors and pending is None:
                    pending = exc
            except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
                if not cancel and not suppress_errors and pending is None:
                    pending = exc
            finally:
                if task.done():
                    self._discard_task(task)

        if pending is not None:
            raise pending

    async def cancel_and_drain(self, name: str | None = None) -> None:
        """Cancel pending tasks, then wait for cancellation cleanup to finish."""
        await self.drain(name, cancel=True)

    def discard(self, task: asyncio.Task[Any]) -> None:
        """Stop tracking *task*, for a task that stops its own owner and cannot await itself."""
        self._discard_task(task)

    def _discard_task(self, task: asyncio.Task[Any]) -> None:
        for name, tasks in tuple(self._tasks.items()):
            if task in tasks:
                tasks.discard(task)
                if not tasks:
                    self._tasks.pop(name, None)
                self._members.pop(task, None)
                return
        for child in self._children.values():
            if task in child.tasks():
                child._discard_task(task)
                return

    def _adopt_registry_tasks(
        self,
        name: str,
        *,
        task_name: str,
        policy: RuntimeTaskPolicy,
    ) -> None:
        registry = self._survivor_registry
        if registry is None:
            return
        tracked = set(self.tasks(name))
        for owned in registry.owned_tasks(self._owner_id):
            if owned.task_name == task_name and owned.task not in tracked:
                member = self._track_task(
                    name,
                    owned.task,
                    policy=policy,
                    owned=owned,
                    _allow_closed=True,
                )
                if owned.state.value == "parked":
                    tracked_member = self._members[member]
                    tracked_member.park()

    async def _run_close(
        self,
        *,
        force: bool,
        phases: tuple[str, ...] | None,
        superseded: asyncio.Task[RuntimeScopeState] | None,
        supersede_timeout: float | None,
    ) -> RuntimeScopeState:
        if superseded is not None:
            done, _pending = await asyncio.wait(
                {superseded},
                timeout=supersede_timeout,
            )
            if done:
                try:
                    superseded.result()
                except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110
                    pass
            else:
                logger.warning(
                    "Graceful RuntimeScope.close() ignored cancellation for %s",
                    self.owner_id,
                )

        selected_cohorts = self.cohorts(force=force)
        selected_finalizers = self._pending_finalizer_names()
        selected = (*selected_finalizers, *selected_cohorts)
        phase_order = selected if phases is None else phases
        if len(set(phase_order)) != len(phase_order) or any(not phase for phase in phase_order):
            raise ValueError("Runtime close phases must be unique non-empty names")
        missing = tuple(cohort for cohort in selected if cohort not in phase_order)
        if missing:
            raise ValueError(f"Runtime close phases omit selected cohorts: {missing!r}")

        first_error: BaseException | None = None
        for phase in phase_order:
            finalizer = self._finalizer_named(phase)
            if finalizer is not None:
                await self._run_finalizer(finalizer)
                continue
            signal = self.signal_cohort(
                phase,
                force=force,
                _exclude_tasks=self._close_joiners,
            )
            phase_error = await self._drain_close_phase(signal)
            first_error = first_error or phase_error

        self._mark_terminal_recursive()
        if first_error is not None:
            raise first_error
        return self.state

    async def _drain_close_phase(
        self,
        signal: RuntimeCohortSignal,
    ) -> BaseException | None:
        try:
            await self.drain_cohort(signal)
        except asyncio.CancelledError as exc:
            controller = asyncio.current_task()
            if controller is not None and controller.cancelling():
                raise
            return exc
        except BaseException as exc:  # noqa: BLE001 - settle every close phase first
            return exc
        return None

    async def _run_finalizer(self, node: _RuntimeFinalizerNode) -> None:
        if node.completed:
            return
        task = node.task
        if task is None:
            task = asyncio.create_task(
                self._invoke_finalizer(node),
                name=f"{node.scope.owner_id}:finalizer:{node.name}",
            )
            node.task = task

        current = asyncio.current_task()
        cancellation_requests = current.cancelling() if current is not None else 0
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancellation_requests:
                task.add_done_callback(partial(node.scope._on_detached_finalizer_done, node))
                raise
            # The finalizer itself was cancelled, not this caller: keep that as its result.
        except BaseException:  # noqa: BLE001, S110 - retained and re-raised below
            pass

        if not task.done():  # pragma: no cover - shield only returns at settlement
            return
        result = node.scope._retain_finalizer_result(node, task)
        if node.task is task:
            node.task = None
        result.unwrap()

    def _on_detached_finalizer_done(
        self,
        node: _RuntimeFinalizerNode,
        task: asyncio.Task[Any],
    ) -> None:
        result = self._retain_finalizer_result(node, task)
        if result.status is RuntimeResultStatus.COMPLETED and node.task is task:
            node.task = None

    def _retain_finalizer_result(
        self,
        node: _RuntimeFinalizerNode,
        task: asyncio.Task[Any],
    ) -> RuntimeTerminalResult:
        if node.retained_task is task:
            assert node.retained_result is not None
            return node.retained_result
        result = _finalizer_result(node, task)
        node.scope._terminal_results.append(result)
        node.retained_task = task
        node.retained_result = result
        if result.status is RuntimeResultStatus.COMPLETED:
            node.completed = True
        return result

    @staticmethod
    async def _invoke_finalizer(node: _RuntimeFinalizerNode) -> Any:
        coroutine = node.factory()
        if isinstance(coroutine, asyncio.Future) or not inspect.iscoroutine(coroutine):
            raise TypeError("RuntimeScope finalizer factory must return a coroutine")
        return await coroutine

    def _on_parked_member_done(self, task: asyncio.Task[Any]) -> None:
        self._discard_task(task)
        self._refresh_terminal_state_upwards()

    def _observe_close_controller(self, task: asyncio.Task[RuntimeScopeState]) -> None:
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None and not self._close_joiners:
            logger.error(
                "Detached RuntimeScope.close() failed for %s",
                self.owner_id,
                exc_info=(type(error), error, error.__traceback__),
            )

    def _close_admission_recursive(self) -> None:
        for scope in self._scope_tree():
            with scope._state_lock:
                if scope._state is not RuntimeScopeState.CLOSED:
                    scope._state = RuntimeScopeState.CLOSING
            if scope._survivor_registry is not None:
                scope._survivor_registry.close_owner(scope.owner_id)

    def _mark_terminal_recursive(self) -> None:
        for scope in reversed(self._scope_tree()):
            with scope._state_lock:
                has_work = bool(scope.tasks())
                scope._state = (
                    RuntimeScopeState.CLOSED_WITH_SURVIVORS
                    if has_work
                    else RuntimeScopeState.CLOSED
                )

    def _refresh_terminal_state_upwards(self) -> None:
        scope: RuntimeScope | None = self
        while scope is not None:
            with scope._state_lock:
                if scope._state not in (
                    RuntimeScopeState.CLOSED,
                    RuntimeScopeState.CLOSED_WITH_SURVIVORS,
                ):
                    break
                scope._state = (
                    RuntimeScopeState.CLOSED_WITH_SURVIVORS
                    if scope.tasks()
                    else RuntimeScopeState.CLOSED
                )
            scope = scope.parent

    def _scope_tree(self) -> tuple[RuntimeScope, ...]:
        descendants = (scope for child in self._children.values() for scope in child._scope_tree())
        return (self, *descendants)

    def _task_members(self) -> tuple[TaskMember, ...]:
        return tuple(member for scope in self._scope_tree() for member in scope._members.values())

    def _pending_finalizer_names(self) -> tuple[str, ...]:
        return tuple(
            node.name
            for scope in self._scope_tree()
            for node in scope._finalizers.values()
            if not node.completed
        )

    def _finalizer_named(self, name: str) -> _RuntimeFinalizerNode | None:
        for scope in self._scope_tree():
            node = scope._finalizers.get(name)
            if node is not None:
                return node
        return None

    def _policy_cohort_names(self) -> set[str]:
        return {
            cohort
            for member in self._task_members()
            for cohort in (
                member.policy.graceful.cohort,
                member.policy.force.cohort,
            )
        }

    def _track_task(
        self,
        name: str,
        task: asyncio.Task[_T],
        *,
        policy: RuntimeTaskPolicy,
        owned: OwnedTask[_T] | None = None,
        _allow_closed: bool = False,
    ) -> asyncio.Task[_T]:
        if not _allow_closed:
            self._require_open()
        existing_member = self.root._member_for_task(task)
        if existing_member is not None:
            if existing_member.scope is self and existing_member.name == name:
                return task
            raise RuntimeError("A runtime task may belong to only one scope member")
        bucket = self._tasks.setdefault(name, set())
        for existing in tuple(bucket):
            if existing.done():
                self._discard_task(existing)
        bucket = self._tasks.setdefault(name, set())
        bucket.add(task)
        self._members[task] = TaskMember(
            scope=self,
            name=name,
            task=task,
            policy=policy,
            owned=owned,
        )
        return task

    def _member_for_task(self, task: asyncio.Task[Any]) -> TaskMember | None:
        for scope in self._scope_tree():
            member = scope._members.get(task)
            if member is not None:
                return member
        return None

    def _bind_running_loop(self) -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        root = self.root
        with root._state_lock:
            if root._loop is None:
                root._loop = loop
            elif root._loop is not loop:
                raise RuntimeError("RuntimeScope cannot span event loops")
        return loop

    def _require_open(self) -> None:
        with self._state_lock:
            self._require_open_locked()

    def _require_open_locked(self) -> None:
        if self._state is not RuntimeScopeState.OPEN:
            raise RuntimeError(f"RuntimeScope {self.owner_id!r} is {self._state.value}")

    def _validate_policy_cohorts(self, policy: RuntimeTaskPolicy) -> None:
        finalizer_names = {name for scope in self.root._scope_tree() for name in scope._finalizers}
        for cohort in (policy.graceful.cohort, policy.force.cohort):
            if cohort in finalizer_names:
                raise RuntimeError(f"Runtime task cohort {cohort!r} collides with a finalizer")

    @staticmethod
    def _validate_raw_task_policy(policy: RuntimeTaskPolicy) -> None:
        if policy.graceful.hard_deadline is not None or policy.force.hard_deadline is not None:
            raise ValueError("Hard-deadline runtime members must start as owned tasks")

    @staticmethod
    def _validate_new_task_name(name: str, coro: Coroutine[Any, Any, Any]) -> None:
        """Reject an invalid tracked-task name before scheduling *coro*."""
        if not name:
            coro.close()
            raise ValueError("RuntimeScope task name must be non-empty")
