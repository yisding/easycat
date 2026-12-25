"""A cohort: the tasks of a :class:`RuntimeScope` that end together, and by which rules.

A scope signals every task of a cohort before it waits for the first one, then
:class:`CohortDrain` waits and applies the deadlines of their policies.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from easycat._internal.concurrency import (
    HardTimeoutStatus,
    OwnedTask,
    checkpoint_pending_cancellation,
    hard_timeout,
)

if TYPE_CHECKING:
    from easycat._internal.task_scope import RuntimeScope


class RuntimeTaskAction(StrEnum):
    """Task action selected when a teardown cohort is signalled."""

    FINISH = "finish"
    CANCEL = "cancel"


@dataclass(frozen=True, slots=True)
class RuntimeMemberPolicy:
    """What happens to a task when its scope closes gracefully, or by force.

    Tasks of one ``cohort`` are signalled together. The deadlines count in seconds from
    that signal: at ``grace_deadline`` a task that was to finish is cancelled, and at
    ``hard_deadline`` the scope stops waiting for it and parks it in the survivor registry.
    """

    cohort: str
    task_action: RuntimeTaskAction
    grace_deadline: float | None = None
    hard_deadline: float | None = None

    def __post_init__(self) -> None:
        if not self.cohort:
            raise ValueError("Runtime member cohort must be non-empty")
        for label, value in (
            ("grace_deadline", self.grace_deadline),
            ("hard_deadline", self.hard_deadline),
        ):
            if value is not None and value < 0:
                raise ValueError(f"{label} must be non-negative")
        if (
            self.grace_deadline is not None
            and self.hard_deadline is not None
            and self.grace_deadline > self.hard_deadline
        ):
            raise ValueError("grace_deadline cannot exceed hard_deadline")


@dataclass(frozen=True, slots=True)
class RuntimeTaskPolicy:
    """The policies of one task: for a graceful close, and for a forced one."""

    graceful: RuntimeMemberPolicy
    force: RuntimeMemberPolicy

    def for_mode(self, *, force: bool) -> RuntimeMemberPolicy:
        """Select the policy for the requested close mode."""
        return self.force if force else self.graceful


DEFAULT_RUNTIME_TASK_POLICY = RuntimeTaskPolicy(
    graceful=RuntimeMemberPolicy(
        cohort="default",
        task_action=RuntimeTaskAction.FINISH,
    ),
    force=RuntimeMemberPolicy(
        cohort="default",
        task_action=RuntimeTaskAction.CANCEL,
    ),
)


@dataclass(slots=True)
class TaskMember:
    scope: RuntimeScope
    name: str
    task: asyncio.Task[Any]
    policy: RuntimeTaskPolicy
    owned: OwnedTask[Any] | None
    parked: bool = False

    def park(self) -> None:
        """Stop waiting for the task; it leaves its scope when it ends after all."""
        if self.parked:
            return
        self.parked = True
        self.task.add_done_callback(self.scope._on_parked_member_done)


@dataclass(frozen=True, slots=True)
class RuntimeCohortSignal:
    """Snapshot produced by a synchronous cohort signal barrier."""

    cohort: str
    force: bool
    tasks: tuple[asyncio.Task[Any], ...]
    _root: RuntimeScope
    _started_at: float
    _members: tuple[TaskMember, ...]

    def includes_action(self, action: RuntimeTaskAction) -> bool:
        """Whether any snapshotted member selected ``action`` for this mode."""
        return any(
            member.policy.for_mode(force=self.force).task_action is action
            for member in self._members
        )


class CohortDrain:
    """Waits until every task of one signalled cohort has ended or was given up on."""

    def __init__(self, signal: RuntimeCohortSignal) -> None:
        self._force = signal.force
        self._started_at = signal._started_at
        # A task that has moved to another scope since the signal is that scope's now.
        self._pending = {
            member.task: member
            for member in signal._members
            if member.scope._members.get(member.task) is member
        }
        # Tasks that this drain cancelled itself, so how they end is not an error.
        self._escalated: set[asyncio.Task[Any]] = set()
        self._errors: list[BaseException] = []

    async def run(self) -> None:
        """Wait for all of them, then raise the first error."""
        current = asyncio.current_task()
        loop = asyncio.get_running_loop()
        while True:
            self._settle_done()
            self._cancel_after_grace(loop.time())
            await self._park_after_hard_deadline(loop.time())
            if not self._pending:
                break
            await checkpoint_pending_cancellation(current)
            cancellation_requests = current.cancelling() if current is not None else 0
            try:
                await asyncio.wait(
                    set(self._pending),
                    timeout=self._next_timeout(loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                if current is None or current.cancelling() > cancellation_requests:
                    raise
        if self._errors:
            raise self._errors[0]

    def _policy(self, member: TaskMember) -> RuntimeMemberPolicy:
        return member.policy.for_mode(force=self._force)

    def _settle_done(self) -> None:
        for task in [task for task in self._pending if task.done()]:
            self._settle(self._pending.pop(task))

    def _settle(self, member: TaskMember) -> None:
        """Let go of a task that has ended, and keep its error unless we cancelled it."""
        member.scope._discard_task(member.task)
        try:
            member.task.result()
        except BaseException as error:  # noqa: BLE001 - run() raises the first one
            cancelled_here = self._policy(member).task_action is RuntimeTaskAction.CANCEL
            if not cancelled_here and member.task not in self._escalated:
                self._errors.append(error)

    def _cancel_after_grace(self, now: float) -> None:
        for task, member in self._pending.items():
            grace_at = self._grace_at(member)
            if grace_at is not None and now >= grace_at:
                task.cancel()
                self._escalated.add(task)

    async def _park_after_hard_deadline(self, now: float) -> None:
        for task, member in tuple(self._pending.items()):
            hard_at = self._hard_at(member)
            if hard_at is None or now < hard_at:
                continue
            assert member.owned is not None
            self._escalated.add(task)
            outcome = await hard_timeout(member.owned, hard_at)
            self._pending.pop(task)
            if outcome.status is HardTimeoutStatus.TIMED_OUT_PARKED:
                member.park()
                continue
            self._settle(member)
            if outcome.error is not None:
                self._errors.append(outcome.error)

    def _next_timeout(self, now: float) -> float | None:
        deadlines = [
            deadline
            for member in self._pending.values()
            for deadline in (self._grace_at(member), self._hard_at(member))
            if deadline is not None
        ]
        return max(min(deadlines) - now, 0.0) if deadlines else None

    def _grace_at(self, member: TaskMember) -> float | None:
        """When to cancel a task that may finish by itself until then."""
        policy = self._policy(member)
        if (
            policy.task_action is not RuntimeTaskAction.FINISH
            or policy.grace_deadline is None
            or member.task in self._escalated
        ):
            return None
        return self._started_at + policy.grace_deadline

    def _hard_at(self, member: TaskMember) -> float | None:
        policy = self._policy(member)
        return None if policy.hard_deadline is None else self._started_at + policy.hard_deadline
