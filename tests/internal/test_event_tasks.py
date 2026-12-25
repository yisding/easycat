"""RuntimeTaskScope attachment and standalone-root ownership contracts."""

from __future__ import annotations

import asyncio
import logging

import pytest

from easycat._internal.event_tasks import RuntimeTaskScope, wait_for_owned_future
from easycat._internal.task_cohort import RuntimeTaskAction
from easycat._internal.task_scope import RuntimeScope, RuntimeScopeState, RuntimeSupervisor


def _task_scope(
    *,
    release_standalone_when_idle: bool = False,
    graceful_action: RuntimeTaskAction = RuntimeTaskAction.FINISH,
    force_action: RuntimeTaskAction = RuntimeTaskAction.FINISH,
) -> RuntimeTaskScope:
    return RuntimeTaskScope(
        owner_label="test-owner",
        member_name="test_member",
        cohort="test-cohort",
        logger=logging.getLogger(__name__),
        failure_message="test task failed",
        drop_if_closed=False,
        release_standalone_when_idle=release_standalone_when_idle,
        graceful_action=graceful_action,
        force_action=force_action,
    )


@pytest.mark.asyncio
async def test_idle_standalone_root_can_release_automatically() -> None:
    tasks = _task_scope(release_standalone_when_idle=True)
    task = tasks.create_task(asyncio.sleep(0), task_name="standalone-work")
    assert task is not None
    standalone = tasks.scope
    assert standalone is not None

    await task
    for _ in range(20):
        if tasks.scope is None:
            break
        await asyncio.sleep(0)

    assert tasks.scope is None
    for _ in range(20):
        if standalone.state is RuntimeScopeState.CLOSED:
            break
        await asyncio.sleep(0)
    assert standalone.state is RuntimeScopeState.CLOSED


def _root(name: str) -> RuntimeScope:
    return RuntimeScope.create_root(
        name=name,
        root_id=f"test-root:{name}",
        supervisor=RuntimeSupervisor(capacity=1),
        survivor_capacity=1,
    )


def test_off_loop_attach_does_not_register_child_before_promotion_fails() -> None:
    loop = asyncio.new_event_loop()
    tasks = _task_scope()
    release: asyncio.Event

    async def start() -> tuple[asyncio.Event, asyncio.Task[None]]:
        blocker = asyncio.Event()
        task = tasks.create_task(blocker.wait(), task_name="standalone-work")
        assert task is not None
        return blocker, task

    release, task = loop.run_until_complete(start())
    parent = _root("off-loop-parent")
    try:
        with pytest.raises(RuntimeError, match="no running event loop"):
            tasks.attach(parent, name="attached-child")

        assert parent.children() == ()
        assert tasks.scope is not None
        assert tasks.scope.tasks("test_member") == (task,)
    finally:
        loop.call_soon_threadsafe(release.set)
        loop.run_until_complete(task)
        loop.run_until_complete(tasks.release_standalone_if_empty())
        loop.close()


@pytest.mark.asyncio
async def test_bind_promotes_active_standalone_task_and_retires_old_root() -> None:
    tasks = _task_scope()
    release = asyncio.Event()
    task = tasks.create_task(release.wait(), task_name="standalone-work")
    assert task is not None
    standalone = tasks.scope
    assert standalone is not None
    attached = _root("attached")

    tasks.bind(attached)

    assert standalone.tasks("test_member") == ()
    assert attached.tasks("test_member") == (task,)
    assert tasks.owns_root is False

    release.set()
    await task
    await tasks.release_standalone_if_empty()

    assert attached.tasks("test_member") == ()
    assert standalone.state is RuntimeScopeState.CLOSED


@pytest.mark.asyncio
async def test_attach_promotes_active_standalone_task_into_named_child() -> None:
    tasks = _task_scope()
    release = asyncio.Event()
    task = tasks.create_task(release.wait(), task_name="standalone-work")
    assert task is not None
    parent = _root("parent")

    tasks.attach(parent, name="attached-child")

    scope = tasks.scope
    assert scope is not None
    assert scope.parent is parent
    assert parent.tasks("test_member") == (task,)

    release.set()
    await task
    await tasks.release_standalone_if_empty()


@pytest.mark.asyncio
async def test_rebind_still_rejects_work_owned_by_an_external_scope() -> None:
    tasks = _task_scope()
    first = _root("first")
    second = _root("second")
    tasks.bind(first)
    release = asyncio.Event()
    task = tasks.create_task(release.wait(), task_name="attached-work")
    assert task is not None

    with pytest.raises(RuntimeError, match="Cannot rebind.*while emissions are active"):
        tasks.bind(second)

    assert first.tasks("test_member") == (task,)
    assert second.tasks("test_member") == ()

    release.set()
    await task


@pytest.mark.asyncio
async def test_failed_promotion_keeps_standalone_ownership_intact() -> None:
    tasks = _task_scope()
    release = asyncio.Event()
    task = tasks.create_task(release.wait(), task_name="standalone-work")
    assert task is not None
    standalone = tasks.scope
    assert standalone is not None
    closed = _root("closed")
    await closed.close()

    with pytest.raises(RuntimeError, match="RuntimeScope .* is closed"):
        tasks.bind(closed)

    assert tasks.scope is standalone
    assert tasks.owns_root is True
    assert standalone.tasks("test_member") == (task,)

    release.set()
    await task
    await tasks.release_standalone_if_empty()


@pytest.mark.asyncio
async def test_cancel_and_drain_closes_standalone_root() -> None:
    tasks = _task_scope()
    started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def worker() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    task = tasks.create_task(worker(), task_name="standalone-work")
    assert task is not None
    standalone = tasks.scope
    assert standalone is not None
    await started.wait()

    await tasks.cancel_and_drain()

    assert task.cancelled()
    assert cleaned_up.is_set()
    assert tasks.scope is None
    assert standalone.state is RuntimeScopeState.CLOSED


@pytest.mark.asyncio
async def test_awaitable_task_owns_async_generator_next_read() -> None:
    tasks = _task_scope()
    closed = False

    async def values():
        nonlocal closed
        try:
            yield "value"
        finally:
            closed = True

    iterator = values()
    task = tasks.create_awaitable_task(
        iterator.__anext__(),
        task_name="sdk-stream-next",
    )
    assert task is not None
    assert task.get_name() == "sdk-stream-next"
    assert tasks.tasks() == (task,)

    assert await task == "value"
    await asyncio.sleep(0)
    assert tasks.tasks() == ()

    await tasks.release_standalone_if_empty()
    await iterator.aclose()
    assert closed


@pytest.mark.asyncio
async def test_attached_scope_can_cancel_workers_during_graceful_close() -> None:
    tasks = _task_scope(
        graceful_action=RuntimeTaskAction.CANCEL,
        force_action=RuntimeTaskAction.CANCEL,
    )
    parent = _root("parent")
    tasks.attach(parent, name="cancel-workers")
    started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def worker() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned_up.set()

    task = tasks.create_task(worker(), task_name="cancelled-work")
    assert task is not None
    await started.wait()

    await parent.close()

    assert task.cancelled()
    assert cleaned_up.is_set()
    assert parent.state is RuntimeScopeState.CLOSED


@pytest.mark.asyncio
async def test_owned_future_hard_timeout_retains_cancellation_resistant_task() -> None:
    tasks = _task_scope()
    cancellation_seen = asyncio.Event()
    release = asyncio.Event()

    async def worker() -> None:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellation_seen.set()

    task = tasks.create_task(worker(), task_name="owned-hard-timeout")
    assert task is not None

    assert await wait_for_owned_future(task, timeout_s=0.01) is False
    await asyncio.wait_for(cancellation_seen.wait(), timeout=1)
    assert tasks.tasks() == (task,)

    release.set()
    await task
    await asyncio.sleep(0)
    await tasks.release_standalone_if_empty()
    assert tasks.tasks() == ()


@pytest.mark.asyncio
async def test_cancelling_owned_future_waiter_does_not_cancel_owned_work() -> None:
    tasks = _task_scope()
    started = asyncio.Event()
    release = asyncio.Event()

    async def worker() -> None:
        started.set()
        await release.wait()

    task = tasks.create_task(worker(), task_name="externally-cancelled-wait")
    assert task is not None
    await started.wait()
    waiter = asyncio.create_task(wait_for_owned_future(task, timeout_s=60.0))
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert task.cancelled() is False
    assert tasks.tasks() == (task,)
    release.set()
    await task
