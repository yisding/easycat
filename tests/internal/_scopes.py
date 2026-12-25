"""A root scope, a task policy and a journal for the tests of ``RuntimeScope``."""

from __future__ import annotations

from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.task_cohort import RuntimeMemberPolicy, RuntimeTaskAction, RuntimeTaskPolicy
from easycat._internal.task_scope import RuntimeScope


def make_root(
    name: str,
    *,
    supervisor: RuntimeSupervisor | None = None,
    survivor_capacity: int = 2,
) -> RuntimeScope:
    return RuntimeScope.create_root(
        name=name,
        root_id=f"test-root:{name}",
        supervisor=supervisor or RuntimeSupervisor(capacity=survivor_capacity),
        survivor_capacity=survivor_capacity,
    )


def task_policy(
    *,
    graceful_cohort: str = "work",
    graceful_action: RuntimeTaskAction = RuntimeTaskAction.FINISH,
    graceful_deadline: float | None = None,
    graceful_hard_deadline: float | None = None,
    force_cohort: str = "work",
    force_action: RuntimeTaskAction = RuntimeTaskAction.CANCEL,
    force_deadline: float | None = None,
    force_hard_deadline: float | None = None,
) -> RuntimeTaskPolicy:
    return RuntimeTaskPolicy(
        graceful=RuntimeMemberPolicy(
            cohort=graceful_cohort,
            task_action=graceful_action,
            grace_deadline=graceful_deadline,
            hard_deadline=graceful_hard_deadline,
        ),
        force=RuntimeMemberPolicy(
            cohort=force_cohort,
            task_action=force_action,
            grace_deadline=force_deadline,
            hard_deadline=force_hard_deadline,
        ),
    )


class RecordingSink:
    def __init__(self) -> None:
        self.records: list[dict[str, object]] = []

    def current_turn_id(self, turn_id: str | None = None) -> str | None:
        return turn_id or "turn-1"

    def append_record(
        self,
        *,
        name: str,
        turn_id: str | None = None,
        data: dict[str, object] | None = None,
    ) -> None:
        self.records.append({"name": name, "turn_id": turn_id, "data": data})
