"""Finalizers run once, in the order of the close, and a failed one can be repeated."""

from __future__ import annotations

import asyncio

import pytest

from easycat._internal.task_scope import RuntimeResultStatus, RuntimeScopeState
from tests.internal._scopes import make_root, task_policy


async def test_runtime_scope_finalizer_registration_rejects_duplicates_and_cohort_collisions() -> (
    None
):
    root = make_root("session")
    root.add_finalizer("disconnect", lambda: asyncio.sleep(0))

    with pytest.raises(RuntimeError, match="already exists"):
        root.create_child("transport").add_finalizer(
            "disconnect",
            lambda: asyncio.sleep(0),
        )

    rejected = asyncio.sleep(0)
    collision_policy = task_policy(
        graceful_cohort="disconnect",
        force_cohort="disconnect",
    )
    with pytest.raises(RuntimeError, match="collides with a finalizer"):
        root.create_task("worker", rejected, policy=collision_policy)
    assert rejected.cr_frame is None

    other = make_root("other")
    other.create_task("worker", asyncio.sleep(0), policy=task_policy())
    with pytest.raises(RuntimeError, match="collides with a task cohort"):
        other.add_finalizer("work", lambda: asyncio.sleep(0))
    await other.cancel_and_drain()


async def test_run_finalizer_shares_attempt_without_closing_task_admission() -> None:
    root = make_root("session")
    child = root.create_child("provider")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def cleanup() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "closed"

    child.add_finalizer("provider-close", cleanup)
    first = asyncio.create_task(root.run_finalizer("provider-close"))
    await started.wait()
    second = asyncio.create_task(child.run_finalizer("provider-close"))
    await asyncio.sleep(0)

    assert calls == 1

    release.set()
    await asyncio.gather(first, second)

    admitted = child.create_task("after-finalize", asyncio.sleep(0))
    await child.drain("after-finalize")
    assert admitted.done()
    assert root.state is RuntimeScopeState.OPEN
    results = root.terminal_results("provider-close")
    assert len(results) == 1
    assert results[0].status is RuntimeResultStatus.COMPLETED
    assert results[0].unwrap() == "closed"

    assert await root.close() is RuntimeScopeState.CLOSED
    assert calls == 1


async def test_run_finalizer_retains_failure_and_retries_factory() -> None:
    root = make_root("session")
    attempts = 0

    async def cleanup() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("provider close failed")

    root.add_finalizer("provider-close", cleanup)

    with pytest.raises(RuntimeError, match="provider close failed"):
        await root.run_finalizer("provider-close")

    assert root.state is RuntimeScopeState.OPEN
    assert root.terminal_results("provider-close")[0].status is RuntimeResultStatus.RAISED

    await root.run_finalizer("provider-close")

    assert attempts == 2
    assert [result.status for result in root.terminal_results("provider-close")] == [
        RuntimeResultStatus.RAISED,
        RuntimeResultStatus.COMPLETED,
    ]
    assert await root.close() is RuntimeScopeState.CLOSED
    assert attempts == 2


async def test_run_finalizer_rejects_new_attempt_after_close_starts() -> None:
    root = make_root("session")
    release = asyncio.Event()
    calls = 0

    async def finalizer() -> None:
        nonlocal calls
        calls += 1

    root.create_task("work", release.wait())
    root.add_finalizer("provider-close", finalizer)
    closing = asyncio.create_task(root.close(phases=("default", "provider-close")))
    await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="is closing"):
        await root.run_finalizer("provider-close")

    release.set()
    assert await closing is RuntimeScopeState.CLOSED
    assert calls == 1


async def test_close_runs_finalizers_at_explicit_positions_between_cohorts() -> None:
    root = make_root("session")
    events: list[str] = []

    async def member(label: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            events.append(f"{label}:drained")

    async def disconnect() -> str:
        events.append("disconnect")
        return "done"

    root.create_task(
        "pipeline",
        member("pipeline"),
        policy=task_policy(force_cohort="pipeline"),
    )
    root.create_task(
        "provider",
        member("provider"),
        policy=task_policy(force_cohort="provider"),
    )
    root.add_finalizer("disconnect", disconnect)
    await asyncio.sleep(0)

    state = await root.close(
        force=True,
        phases=("pipeline", "disconnect", "provider"),
    )

    assert state is RuntimeScopeState.CLOSED
    assert events.index("pipeline:drained") < events.index("disconnect")
    assert events.index("disconnect") < events.index("provider:drained")
    result = root.terminal_results("disconnect")[0]
    assert result.status is RuntimeResultStatus.COMPLETED
    assert result.unwrap() == "done"


async def test_failed_finalizer_retains_error_and_retries_without_rerunning_successes() -> None:
    root = make_root("session")
    attempts = 0
    successful_calls = 0

    async def flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("disconnect failed")
        return "recovered"

    async def successful() -> None:
        nonlocal successful_calls
        successful_calls += 1

    root.add_finalizer("flaky", flaky)
    root.add_finalizer("successful", successful)

    with pytest.raises(RuntimeError, match="disconnect failed"):
        await root.close(phases=("flaky", "successful"))
    assert root.state is RuntimeScopeState.CLOSING
    assert successful_calls == 0
    first = root.terminal_results("flaky")[0]
    assert first.status is RuntimeResultStatus.RAISED

    assert await root.close(phases=("flaky", "successful")) is RuntimeScopeState.CLOSED
    assert attempts == 2
    assert successful_calls == 1
    results = root.terminal_results("flaky")
    assert [result.status for result in results] == [
        RuntimeResultStatus.RAISED,
        RuntimeResultStatus.COMPLETED,
    ]
    assert results[1].unwrap() == "recovered"


async def test_force_supersession_reuses_in_flight_finalizer_task() -> None:
    root = make_root("session")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def finalizer() -> None:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()

    root.add_finalizer("disconnect", finalizer)
    graceful = asyncio.create_task(root.close(phases=("disconnect",)))
    await started.wait()

    force = asyncio.create_task(
        root.close(
            force=True,
            phases=("disconnect",),
            supersede_timeout=0.1,
        )
    )
    await asyncio.sleep(0)
    assert calls == 1

    release.set()
    assert await force is RuntimeScopeState.CLOSED
    assert await graceful is RuntimeScopeState.CLOSED
    assert calls == 1
    assert len(root.terminal_results("disconnect")) == 1


async def test_superseded_finalizer_retains_error_when_replacement_fails_before_join() -> None:
    root = make_root("session")
    started = asyncio.Event()
    release = asyncio.Event()

    async def finalizer() -> None:
        started.set()
        await release.wait()
        raise RuntimeError("detached disconnect failed")

    root.add_finalizer("disconnect", finalizer)
    graceful = asyncio.create_task(root.close(phases=("disconnect",)))
    await started.wait()
    force = asyncio.create_task(
        root.close(
            force=True,
            phases=("missing",),
            supersede_timeout=0.1,
        )
    )

    with pytest.raises(ValueError, match="omit selected cohorts"):
        await force
    with pytest.raises(ValueError, match="omit selected cohorts"):
        await graceful

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    results = root.terminal_results("disconnect")
    assert len(results) == 1
    assert results[0].status is RuntimeResultStatus.RAISED
    with pytest.raises(RuntimeError, match="detached disconnect failed"):
        results[0].unwrap()

    # A later close observes the already-retained attempt without duplicating
    # its evidence; a subsequent close may then retry the failed finalizer.
    with pytest.raises(RuntimeError, match="detached disconnect failed"):
        await root.close(phases=("disconnect",))
    assert root.terminal_results("disconnect") == results


async def test_cancelled_finalizer_is_retained_and_propagated_as_cancellation() -> None:
    root = make_root("session")

    async def cancelled() -> None:
        raise asyncio.CancelledError

    root.add_finalizer("disconnect", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await root.close(phases=("disconnect",))

    result = root.terminal_results("disconnect")[0]
    assert result.status is RuntimeResultStatus.CANCELLED
    with pytest.raises(asyncio.CancelledError):
        result.unwrap()


async def test_finalizer_admission_closes_with_scope() -> None:
    root = make_root("session")
    await root.close(force=True)

    with pytest.raises(RuntimeError, match="is closed"):
        root.add_finalizer("late", lambda: asyncio.sleep(0))
