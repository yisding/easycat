"""Child scopes, and what ``RuntimeScope.close()`` does with each cohort of tasks."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine

import pytest

from easycat._internal.concurrency import RuntimeSupervisor, SurvivorCapacityError
from easycat._internal.task_cohort import RuntimeMemberPolicy, RuntimeTaskAction
from easycat._internal.task_scope import RuntimeScope, RuntimeScopeState
from tests.internal._scopes import RecordingSink, make_root, task_policy


def test_runtime_scope_child_hierarchy_shares_explicit_root_registry() -> None:
    root = make_root("session")
    router = root.create_child("audio-router")
    inline = router.create_child("inline-send")

    assert root.parent is None
    assert root.root is root
    assert root.children() == (router,)
    assert router.parent is root
    assert router.root is root
    assert router.children() == (inline,)
    assert inline.parent is router
    assert inline.root is root
    assert inline.owner_id == "session/audio-router/inline-send"
    assert inline.survivor_registry is root.survivor_registry


def test_runtime_scope_child_requires_attached_root_and_unique_name() -> None:
    with pytest.raises(RuntimeError, match="explicitly attached lifecycle root"):
        RuntimeScope().create_child("worker")

    root = make_root("session")
    root.create_child("worker")
    with pytest.raises(RuntimeError, match="already exists"):
        root.create_child("worker")


async def test_prune_empty_child_forgets_settled_owner_metadata() -> None:
    root = make_root("session", survivor_capacity=1)
    child = root.create_child("provider-attempt")
    owner_id = child.owner_id
    release = asyncio.Event()
    task = await child.start_owned_task("close", release.wait)

    assert root.prune_empty_child(child) is False
    assert root.children() == (child,)

    release.set()
    await task
    await child.drain()

    assert root.prune_empty_child(child) is True
    assert root.children() == ()
    assert child.state is RuntimeScopeState.CLOSED
    registry = root.survivor_registry
    assert registry is not None
    assert owner_id not in registry._owner_states


async def test_prune_empty_child_preserves_retained_terminal_evidence() -> None:
    root = make_root("session")
    child = root.create_child("provider-attempt")
    child.add_finalizer("close", lambda: asyncio.sleep(0))
    await root.run_finalizer("close")

    assert root.prune_empty_child(child) is False
    assert root.children() == (child,)
    assert child.terminal_results("close")


async def test_runtime_scope_owned_child_charges_and_releases_both_quotas() -> None:
    supervisor = RuntimeSupervisor(capacity=2)
    root = make_root("session", supervisor=supervisor, survivor_capacity=2)
    child = root.create_child("inline-send")
    release = asyncio.Event()

    task = await child.start_owned_task("send", release.wait)

    registry = root.survivor_registry
    assert registry is not None
    assert root.tasks("send") == (task,)
    assert child.tasks("send") == (task,)
    assert registry.active_count == 1
    assert supervisor.active_count == 1

    release.set()
    await root.drain("send")

    assert root.empty
    assert registry.active_count == 0
    assert supervisor.active_count == 0


async def test_runtime_scope_children_share_root_capacity() -> None:
    supervisor = RuntimeSupervisor(capacity=2)
    root = make_root("session", supervisor=supervisor, survivor_capacity=1)
    first = root.create_child("first")
    second = root.create_child("second")
    release = asyncio.Event()

    task = await first.start_owned_task("worker", release.wait)
    with pytest.raises(SurvivorCapacityError) as exc_info:
        await second.start_owned_task("worker", asyncio.Event().wait)
    assert exc_info.value.quota == "root"

    release.set()
    await task
    await root.drain()


async def test_runtime_scope_roots_share_runtime_capacity() -> None:
    supervisor = RuntimeSupervisor(capacity=1)
    first_root = make_root("first-root", supervisor=supervisor, survivor_capacity=1)
    second_root = make_root("second-root", supervisor=supervisor, survivor_capacity=1)
    first = first_root.create_child("worker")
    second = second_root.create_child("worker")
    release = asyncio.Event()

    task = await first.start_owned_task("job", release.wait)
    with pytest.raises(SurvivorCapacityError) as exc_info:
        await second.start_owned_task("job", asyncio.Event().wait)
    assert exc_info.value.quota == "runtime"

    release.set()
    await task
    await first_root.drain()


async def test_runtime_scope_adopts_task_when_caller_is_cancelled_during_start() -> None:
    supervisor = RuntimeSupervisor(capacity=1)
    root = make_root("session", supervisor=supervisor, survivor_capacity=1)
    child = root.create_child("inline-send")
    release = asyncio.Event()
    cleanup_started = asyncio.Event()

    async def stubborn_work() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await release.wait()

    def cancel_during_factory() -> Coroutine[object, object, None]:
        caller = asyncio.current_task()
        assert caller is not None
        caller.cancel()
        return stubborn_work()

    async def start() -> None:
        await child.start_owned_task("send", cancel_during_factory)

    caller = asyncio.create_task(start())
    with pytest.raises(asyncio.CancelledError):
        await caller
    await cleanup_started.wait()

    retained = child.tasks("send")
    assert len(retained) == 1
    assert supervisor.active_count == 1
    assert supervisor.survivor_count == 1

    release.set()
    await root.drain("send")
    assert root.empty
    assert supervisor.active_count == 0


def test_runtime_member_policy_validates_deadline_contract() -> None:
    with pytest.raises(ValueError, match="must be non-negative"):
        RuntimeMemberPolicy(
            cohort="work",
            task_action=RuntimeTaskAction.FINISH,
            grace_deadline=-0.1,
        )
    with pytest.raises(ValueError, match="cannot exceed"):
        RuntimeMemberPolicy(
            cohort="work",
            task_action=RuntimeTaskAction.FINISH,
            grace_deadline=0.2,
            hard_deadline=0.1,
        )


async def test_hard_deadline_requires_an_owned_task() -> None:
    root = make_root("session")
    hard_policy = task_policy(force_hard_deadline=0.1)

    raw_hard_deadline = asyncio.sleep(0)
    with pytest.raises(ValueError, match="must start as owned tasks"):
        root.create_task("raw-hard-deadline", raw_hard_deadline, policy=hard_policy)
    assert raw_hard_deadline.cr_frame is None


async def test_signal_cohort_selects_its_members_and_lets_them_finish() -> None:
    root = make_root("session")
    release = asyncio.Event()
    text_policy = task_policy(graceful_cohort="text")
    prompt_policy = task_policy(graceful_cohort="prompt")

    text_task = root.create_task("text", release.wait(), policy=text_policy)
    prompt_task = root.create_task("prompt", release.wait(), policy=prompt_policy)

    signal = root.signal_cohort("text", force=False)

    assert signal.tasks == (text_task,)
    assert not text_task.cancelling()
    assert not prompt_task.cancelling()

    release.set()
    await root.drain()


async def test_runtime_task_policy_selects_independent_mode_cohorts() -> None:
    root = make_root("session")
    release = asyncio.Event()
    policy = task_policy(graceful_cohort="prompt", force_cohort="pipeline")
    root.create_task("member", release.wait(), policy=policy)

    assert root.cohorts(force=False) == ("prompt",)
    assert root.cohorts(force=True) == ("pipeline",)

    release.set()
    await root.drain()


async def test_graceful_finish_member_completes_without_cancellation() -> None:
    root = make_root("session")
    release = asyncio.Event()
    policy = task_policy(graceful_cohort="prompt", force_cohort="prompt")
    prompt = root.create_task("prompt", release.wait(), policy=policy)
    closing = asyncio.create_task(root.close(phases=("prompt",)))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert not prompt.cancelling()
    assert not closing.done()

    release.set()
    assert await closing is RuntimeScopeState.CLOSED
    assert root.state is RuntimeScopeState.CLOSED


async def test_force_close_cancels_the_whole_cohort_before_awaiting_any_member() -> None:
    root = make_root("session")
    cleanup_observations: list[tuple[str, bool]] = []
    tasks: dict[str, asyncio.Task[None]] = {}
    policy = task_policy(force_cohort="pipeline")

    async def member(label: str) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            sibling = "tts" if label == "pipeline" else "pipeline"
            sibling_cancelled = tasks[sibling].cancelling() > 0
            cleanup_observations.append((label, sibling_cancelled))
            raise

    for label in ("pipeline", "tts"):
        tasks[label] = root.create_task(label, member(label), policy=policy)
    await asyncio.sleep(0)

    assert await root.close(force=True, phases=("pipeline",)) is RuntimeScopeState.CLOSED

    assert sorted(cleanup_observations) == [("pipeline", True), ("tts", True)]


async def test_close_respects_explicit_phase_order_without_total_ordering_siblings() -> None:
    root = make_root("session")
    events: list[str] = []

    async def member(label: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            events.append(f"{label}:cancelled")
            await asyncio.sleep(0)
            events.append(f"{label}:drained")

    root.create_task("prompt", member("prompt"), policy=task_policy(force_cohort="prompt"))
    pipeline_policy = task_policy(force_cohort="pipeline")
    for label in ("pipeline", "tts"):
        root.create_task(label, member(label), policy=pipeline_policy)
    await asyncio.sleep(0)

    await root.close(force=True, phases=("prompt", "pipeline"))

    pipeline_cancels = {events.index("pipeline:cancelled"), events.index("tts:cancelled")}
    assert events.index("prompt:drained") < min(pipeline_cancels)
    assert max(pipeline_cancels) < events.index("pipeline:drained")
    assert max(pipeline_cancels) < events.index("tts:drained")


async def test_finish_policy_propagates_failure_after_draining_siblings() -> None:
    root = make_root("session")
    sibling_drained = asyncio.Event()
    policy = task_policy(graceful_action=RuntimeTaskAction.FINISH)

    async def fail() -> None:
        raise RuntimeError("member failed")

    async def sibling() -> None:
        await asyncio.sleep(0)
        sibling_drained.set()

    root.create_task("failure", fail(), policy=policy)
    root.create_task("sibling", sibling(), policy=policy)

    signal = root.signal_cohort("work", force=False)
    with pytest.raises(RuntimeError, match="member failed"):
        await root.drain_cohort(signal)

    assert sibling_drained.is_set()
    assert root.empty


async def test_cancel_policy_swallows_cancellation_cleanup_failure() -> None:
    root = make_root("session")
    policy = task_policy(force_action=RuntimeTaskAction.CANCEL)

    async def fail_during_cancel() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None

    root.create_task("failure", fail_during_cancel(), policy=policy)
    await asyncio.sleep(0)

    signal = root.signal_cohort("work", force=True)
    await root.drain_cohort(signal)

    assert root.empty


async def test_grace_deadline_escalates_finish_member_to_task_cancellation() -> None:
    root = make_root("session")
    cancelled = asyncio.Event()
    policy = task_policy(
        graceful_deadline=0.01,
        graceful_action=RuntimeTaskAction.FINISH,
    )

    async def work() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    task = root.create_task("work", work(), policy=policy)
    await asyncio.sleep(0)

    assert await root.close(phases=("work",)) is RuntimeScopeState.CLOSED
    assert task.cancelled()
    assert cancelled.is_set()


async def test_hard_deadline_parks_owned_survivor_and_completion_closes_scope() -> None:
    supervisor = RuntimeSupervisor(capacity=1)
    root = make_root("session", supervisor=supervisor, survivor_capacity=1)
    release = asyncio.Event()
    cancellation_seen = asyncio.Event()
    policy = task_policy(force_hard_deadline=0.01)

    async def stubborn_work() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellation_seen.set()

    task = await root.start_owned_task("cleanup", stubborn_work, policy=policy)

    state = await root.close(force=True, phases=("work",))

    assert state is RuntimeScopeState.CLOSED_WITH_SURVIVORS
    assert root.state is RuntimeScopeState.CLOSED_WITH_SURVIVORS
    assert cancellation_seen.is_set()
    assert supervisor.survivor_count == 1
    assert root.tasks() == (task,)

    release.set()
    await task
    await asyncio.sleep(0)

    assert root.state is RuntimeScopeState.CLOSED
    assert root.empty
    assert supervisor.active_count == 0


async def test_force_close_supersedes_unbounded_graceful_close() -> None:
    root = make_root("session")
    started = asyncio.Event()

    async def work() -> None:
        started.set()
        await asyncio.Event().wait()

    task = root.create_task("work", work(), policy=task_policy())
    await started.wait()
    graceful = asyncio.create_task(root.close(phases=("work",)))
    await asyncio.sleep(0)
    assert root.state is RuntimeScopeState.CLOSING
    assert not graceful.done()

    force_state = await root.close(
        force=True,
        phases=("work",),
        supersede_timeout=0.1,
    )

    assert force_state is RuntimeScopeState.CLOSED
    assert await graceful is RuntimeScopeState.CLOSED
    assert task.cancelled()


async def test_concurrent_owned_close_callers_are_both_detached_from_force_cohort() -> None:
    root = make_root("session")
    begin = asyncio.Event()

    async def close_from_member() -> RuntimeScopeState:
        await begin.wait()
        return await root.close(force=True, phases=("work",))

    first = asyncio.create_task(close_from_member())
    second = asyncio.create_task(close_from_member())
    policy = task_policy(force_cohort="work")
    root.add_task("first-close", first, policy=policy)
    root.add_task("second-close", second, policy=policy)
    begin.set()

    states = await asyncio.gather(first, second)

    assert states == [RuntimeScopeState.CLOSED, RuntimeScopeState.CLOSED]
    assert not first.cancelled()
    assert not second.cancelled()
    assert root.empty


async def test_close_rejects_phase_list_that_omits_selected_member() -> None:
    root = make_root("session")
    root.create_task("work", asyncio.Event().wait(), policy=task_policy())

    with pytest.raises(ValueError, match="omit selected cohorts"):
        await root.close(force=True, phases=("other",))

    assert root.state is RuntimeScopeState.CLOSING
    assert await root.close(force=True, phases=("work",)) is RuntimeScopeState.CLOSED


async def test_close_propagates_cancelled_finish_member_after_marking_terminal() -> None:
    root = make_root("session")
    task = root.create_task("work", asyncio.Event().wait(), policy=task_policy())
    task.cancel()
    await asyncio.sleep(0)

    with pytest.raises(asyncio.CancelledError):
        await root.close(phases=("work",))

    assert root.state is RuntimeScopeState.CLOSED


async def test_close_settles_remaining_cohorts_before_propagating_failure() -> None:
    root = make_root("session")
    later_finished = asyncio.Event()

    async def fail() -> None:
        raise RuntimeError("cohort failed")

    root.create_task("failing", fail(), policy=task_policy(graceful_cohort="first"))
    root.create_task(
        "later",
        later_finished.wait(),
        policy=task_policy(
            graceful_cohort="second",
            graceful_action=RuntimeTaskAction.CANCEL,
        ),
    )
    await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="cohort failed"):
        await root.close(phases=("first", "second"))

    assert root.state is RuntimeScopeState.CLOSED
    assert root.empty


async def test_closed_scope_rejects_all_admission_paths_without_running_factories() -> None:
    root = make_root("session")
    root.create_task("bind-loop", asyncio.sleep(0))
    await root.close(force=True, phases=("default",))
    factory_called = False

    rejected = asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="is closed"):
        root.create_task("rejected", rejected)
    assert rejected.cr_frame is None

    def factory() -> Coroutine[object, object, None]:
        nonlocal factory_called
        factory_called = True
        return asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="is closed"):
        await root.start_owned_task("owned-rejected", factory)
    assert not factory_called

    with pytest.raises(RuntimeError, match="is closed"):
        root.create_child("late-child")

    sink = RecordingSink()
    journaled = asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="is closed"):
        root.create_journaled_task(journaled, name="journaled-rejected", journal_sink=sink)
    assert journaled.cr_frame is None
    assert sink.records == [
        {
            "name": "task_rejected",
            "turn_id": "turn-1",
            "data": {"task_name": "journaled-rejected", "reason": "scope_closed"},
        }
    ]


async def test_cohort_signal_reports_selected_task_actions() -> None:
    root = make_root("session")
    blocker = asyncio.Event()
    root.create_task(
        "finish",
        blocker.wait(),
        policy=task_policy(force_action=RuntimeTaskAction.FINISH),
    )
    root.create_task(
        "cancel",
        blocker.wait(),
        policy=task_policy(force_action=RuntimeTaskAction.CANCEL),
    )

    finish = root.signal_cohort("work", force=True)

    assert finish.includes_action(RuntimeTaskAction.FINISH)
    assert finish.includes_action(RuntimeTaskAction.CANCEL)

    blocker.set()
    await root.drain_cohort(finish)


async def test_cohort_signal_does_not_drain_task_after_ownership_transfer() -> None:
    root = make_root("session")
    detached = RuntimeScope(name="detached")
    release = asyncio.Event()
    task = root.create_task(
        "delivery",
        release.wait(),
        policy=task_policy(force_action=RuntimeTaskAction.FINISH),
    )
    signal = root.signal_cohort("work", force=True)

    root.discard(task)
    detached.add_task("delivery", task)

    await root.drain_cohort(signal)
    assert not task.done()

    release.set()
    await detached.drain("delivery")
