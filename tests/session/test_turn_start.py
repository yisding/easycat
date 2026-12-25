"""A turn of the caller starts: the STT stream opens, or the turn is rejected."""

from __future__ import annotations

import asyncio

import pytest

from easycat._internal.log_context import bind_turn
from easycat._internal.teardown_budgets import (
    SESSION_FORCE_START_LOCK_TIMEOUT_S,
    SESSION_STT_REJECTION_CLEANUP_CANCEL_GRACE_TIMEOUT_S,
    SESSION_STT_REJECTION_CLEANUP_JOIN_TIMEOUT_S,
)
from easycat.cancel import CancelToken
from easycat.events import (
    Error,
    ErrorStage,
    EventBus,
    TurnStarted,
)
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManagerState, TurnPublication
from easycat.stt.base import STTBase
from easycat.timeouts import TimeoutConfig
from tests.session._session_core_helpers import _make_chunk as _chunk
from tests.session._turn_helpers import (
    CountingSTT,
    _await_provider_error_notification_parked,
    _config,
    _current_turn_log_context,
)


def test_rejected_stt_cleanup_fits_force_start_lock_budget() -> None:
    assert (
        SESSION_STT_REJECTION_CLEANUP_JOIN_TIMEOUT_S
        + SESSION_STT_REJECTION_CLEANUP_CANCEL_GRACE_TIMEOUT_S
        <= SESSION_FORCE_START_LOCK_TIMEOUT_S
    )


@pytest.mark.asyncio
async def test_on_turn_started_creates_turn_context() -> None:
    """``on_turn_started`` should install a fresh TurnContext on Session."""
    session = Session(_config())
    # Mark the session as 'running' so the gate passes.
    session._is_running = True
    assert session._turn is None

    try:
        await session._turn_start.on_turn_started(TurnStarted(turn_id="t-1"))

        assert session._turn is not None
        assert session._turn.id == "t-1"
        assert session._stt_committer.is_active
    finally:
        await session._stt_committer.cancel(session._turn)


@pytest.mark.asyncio
async def test_on_turn_started_does_not_leave_task_bound_to_turn() -> None:
    """Turn startup tags its own logs but does not leak into later task logs."""
    bind_turn(None)
    session = Session(_config())
    session._is_running = True

    try:
        await session._turn_start.on_turn_started(TurnStarted(turn_id="t-context"))

        assert session._turn is not None
        assert session._turn.id == "t-context"
        assert _current_turn_log_context() == "-"
    finally:
        await session._stt_committer.cancel(session._turn)


@pytest.mark.asyncio
async def test_stale_publication_cannot_replace_successor_after_admission_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session(_config())
    session._is_running = True
    admission_waiting = asyncio.Event()
    release_admission = asyncio.Event()

    async def _wait_during_admission() -> None:
        admission_waiting.set()
        await release_admission.wait()

    monkeypatch.setattr(session._preemptive, "cancel", _wait_during_admission)
    publication = TurnPublication(
        source="hand_built",
        session_id=session.session_id,
        turn_id="stale-request",
        cancel_token=CancelToken(),
        activity=session._turn_manager.capture_activity(),
    )
    publishing = asyncio.create_task(session._turn_start.on_turn_publication(publication))
    await admission_waiting.wait()

    successor = TurnContext("successor", CancelToken())
    session._turn = successor
    session._turn_manager._transition(TurnManagerState.USER_SPEAKING, reason="test", observe=False)
    release_admission.set()
    await publishing

    assert session._turn is successor
    assert not successor.cancel_token.is_cancelled
    assert not session._stt_committer.is_active


@pytest.mark.asyncio
async def test_successor_turn_closes_stranded_stt_stream_before_starting() -> None:
    """A barge-in cannot start a second stream while the prior close is live."""

    class BlockingLifecycleSTT(STTBase):
        def __init__(self) -> None:
            super().__init__()
            self.start_calls = 0
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()

        async def _on_start(self) -> None:
            self.start_calls += 1

        async def _on_end(self) -> None:
            self.close_started.set()
            await self.release_close.wait()

    stt = BlockingLifecycleSTT()
    session = Session(_config(stt=stt))
    session._is_running = True

    try:
        await session._turn_start.on_turn_started(TurnStarted(turn_id="old-turn"))
        old_turn = session._turn
        assert old_turn is not None

        # Model the committed-transcript fast path: the old turn has released
        # its active flag, but the provider close task and event consumer still
        # own the prior stream. STTBase correctly refuses a second start until
        # that lifecycle has completed.
        session._stt_committer.mark_inactive()
        close_task = session._runtime_scope.create_task(
            session._stt_committer.FINAL_CLOSE_TASK_NAME,
            session._stt_committer.end_stream(old_turn),
        )
        await asyncio.wait_for(stt.close_started.wait(), timeout=0.25)

        await asyncio.wait_for(
            session._turn_start.on_turn_started(TurnStarted(turn_id="successor-turn")),
            timeout=0.25,
        )

        assert close_task.cancelled()
        assert stt.start_calls == 2
        assert session._turn is not None
        assert session._turn.id == "successor-turn"
        assert session._stt_committer.is_active
    finally:
        stt.release_close.set()
        await session._stt_committer.cancel(session._turn)


@pytest.mark.asyncio
async def test_completed_stt_close_does_not_force_successor_teardown() -> None:
    """Drained final-close bookkeeping is not a live successor handoff."""

    class CountingLifecycleSTT(STTBase):
        def __init__(self) -> None:
            super().__init__()
            self.end_calls = 0

        async def _on_end(self) -> None:
            self.end_calls += 1

    stt = CountingLifecycleSTT()
    session = Session(_config(stt=stt))
    session._is_running = True

    try:
        await session._turn_start.on_turn_started(TurnStarted(turn_id="old-turn"))
        old_turn = session._turn
        assert old_turn is not None

        session._stt_committer.mark_inactive()
        close_task = session._runtime_scope.create_task(
            session._stt_committer.FINAL_CLOSE_TASK_NAME,
            session._stt_committer.end_stream(old_turn),
        )
        await close_task
        await asyncio.sleep(0)

        assert not session._stt_committer.requires_successor_handoff
        await session._turn_start.on_turn_started(TurnStarted(turn_id="successor-turn"))

        assert stt.end_calls == 1
    finally:
        await session._stt_committer.cancel(session._turn)


@pytest.mark.asyncio
async def test_rejected_start_cleanup_join_is_bounded_when_cleanup_resists_cancellation(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled caller escapes rejected-start cleanup within its join budget.

    Regression test: the post-cancellation join used to loop on
    ``asyncio.shield`` with no deadline, so an STT cleanup that swallowed
    cancellation made the publication caller — and transitively
    ``stop(force=True)`` awaiting the pipeline task — hang forever.
    """
    monkeypatch.setattr(
        "easycat.session._turn_start.SESSION_STT_REJECTION_CLEANUP_JOIN_TIMEOUT_S", 0.05
    )
    monkeypatch.setattr(
        "easycat.session._turn_start.SESSION_STT_REJECTION_CLEANUP_CANCEL_GRACE_TIMEOUT_S", 0.05
    )

    session = Session(_config())
    session._is_running = True
    cleanup_entered = asyncio.Event()
    release_cleanup = asyncio.Event()
    original_cancel = session._stt_committer.cancel

    async def _cancellation_resistant_cancel(turn: TurnContext | None = None) -> bool:
        _ = turn
        cleanup_entered.set()
        while not release_cleanup.is_set():
            try:
                await release_cleanup.wait()
            except asyncio.CancelledError:
                pass
        return True

    def _rejection_cleanup_tasks(turn_id: str) -> list[asyncio.Task[object]]:
        name = f"stt-start-rejection-cleanup-{turn_id}"
        return [task for task in asyncio.all_tasks() if task.get_name() == name]

    driver: asyncio.Task[tuple[bool, asyncio.CancelledError | None]] | None = None
    turn_id = ""
    try:
        await session._turn_start.on_turn_started(TurnStarted(turn_id="rejected-start"))
        turn = session._turn
        assert turn is not None
        turn_id = turn.id
        monkeypatch.setattr(
            session._stt_committer,
            "cancel",
            _cancellation_resistant_cancel,
        )
        publication = TurnPublication(
            source="voice",
            session_id=session.session_id,
            turn_id=turn.id,
            cancel_token=turn.cancel_token,
            activity=None,
        )
        driver = asyncio.create_task(
            session._turn_start._cleanup_rejected_stt_start(publication, turn)
        )
        await asyncio.wait_for(cleanup_entered.wait(), timeout=1)

        driver.cancel()
        # The bounded join must let the cancelled caller return promptly even
        # though the cleanup task never settles; pre-fix this awaited forever.
        cleanup_complete, cancellation = await asyncio.wait_for(driver, timeout=1)

        assert cleanup_complete is False
        assert isinstance(cancellation, asyncio.CancelledError)
        assert "exceeded its cancellation join budget" in caplog.text
        orphans = _rejection_cleanup_tasks(turn.id)
        assert len(orphans) == 1
        assert not orphans[0].done()
    finally:
        release_cleanup.set()
        if driver is not None:
            await asyncio.gather(driver, return_exceptions=True)
        for task in _rejection_cleanup_tasks(turn_id):
            await asyncio.gather(task, return_exceptions=True)
        await original_cancel(session._turn)


@pytest.mark.asyncio
async def test_manual_turn_before_session_start_is_rejected() -> None:
    session = Session(_config())
    observed: list[TurnStarted] = []
    session.event_bus.subscribe(TurnStarted, observed.append)

    publication = await session._turn_start.on_turn_publication(
        TurnPublication(
            source="voice",
            session_id=session.session_id,
            turn_id="not-running",
            cancel_token=CancelToken(),
            activity=session._turn_manager.capture_activity(),
        )
    )

    assert publication.admission_rejected is True
    with pytest.raises(RuntimeError, match="not running"):
        await session.start_turn()
    assert observed == []
    assert session._turn_manager.state is TurnManagerState.IDLE
    assert session._turn is None
    assert not session._stt_committer.is_active


@pytest.mark.asyncio
async def test_stale_activity_during_blocked_stt_start_rejects_and_closes_stream() -> None:
    class _BlockingPartialStartSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def start_stream(self) -> None:
            self.stream_open = True
            self.started.set()
            await self.release.wait()

    stt = _BlockingPartialStartSTT()
    session = Session(_config(stt=stt))
    session._is_running = True
    observed: list[TurnStarted] = []
    session.event_bus.subscribe(TurnStarted, observed.append)
    starting = asyncio.create_task(session._turn_manager._begin_turn("stale-start"))

    await stt.started.wait()
    turn = session._turn
    assert turn is not None
    session._turn_manager.reset()
    stt.release.set()
    await starting

    assert observed == []
    assert session._turn_manager.state is TurnManagerState.IDLE
    assert session._turn is turn
    assert stt.stream_open is False
    assert stt.end_stream_calls == 1
    assert not session._stt_committer.is_active
    session._cancellation.reset_turn_state()


@pytest.mark.asyncio
async def test_cancellation_during_blocked_stt_start_cleans_up_before_reraising() -> None:
    class _CancellationPartialStartSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.started = asyncio.Event()

        async def start_stream(self) -> None:
            self.stream_open = True
            self.started.set()
            await asyncio.Event().wait()

    stt = _CancellationPartialStartSTT()
    session = Session(_config(stt=stt))
    session._is_running = True
    observed: list[TurnStarted] = []
    session.event_bus.subscribe(TurnStarted, observed.append)
    starting = asyncio.create_task(session._turn_manager._begin_turn("cancelled-start"))

    await stt.started.wait()
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert observed == []
    assert session._turn_manager.state is TurnManagerState.IDLE
    assert session._turn is None
    assert stt.stream_open is False
    assert stt.end_stream_calls == 1
    assert not session._stt_committer.is_active


@pytest.mark.asyncio
async def test_cancellation_during_start_error_notification_follows_cleanup() -> None:
    class _PartialStartFailureSTT(CountingSTT):
        async def start_stream(self) -> None:
            self.stream_open = True
            raise RuntimeError("start failed after opening stream")

    stt = _PartialStartFailureSTT(transcript="")
    session = Session(_config(stt=stt))
    session._is_running = True
    error_handler_started = asyncio.Event()

    async def _block_error(_event: Error) -> None:
        error_handler_started.set()
        await asyncio.Event().wait()

    session.event_bus.subscribe(Error, _block_error)
    starting = asyncio.create_task(session._turn_manager._begin_turn("cancel-error-emit"))
    await error_handler_started.wait()
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert session._turn_manager.state is TurnManagerState.IDLE
    assert session._turn_manager._current_turn_id is None
    assert session._turn is None
    assert stt.stream_open is False
    assert stt.end_stream_calls == 1
    assert not session._stt_committer.is_active


@pytest.mark.asyncio
async def test_strict_start_error_subscriber_raises_only_after_cleanup() -> None:
    class _PartialStartFailureSTT(CountingSTT):
        async def start_stream(self) -> None:
            self.stream_open = True
            raise RuntimeError("start failed after opening stream")

    bus = EventBus(handler_error_policy="raise")
    stt = _PartialStartFailureSTT(transcript="")
    session = Session(_config(stt=stt, event_bus=bus))
    session._is_running = True

    def _raise_from_error(_event: Error) -> None:
        raise RuntimeError("strict error subscriber failed")

    bus.subscribe(Error, _raise_from_error)
    with pytest.raises(RuntimeError, match="strict error subscriber failed"):
        await session._turn_manager._begin_turn("strict-error-emit")

    assert session._turn_manager.state is TurnManagerState.IDLE
    assert session._turn_manager._current_turn_id is None
    assert session._turn is None
    assert stt.stream_open is False
    assert stt.end_stream_calls == 1
    assert not session._stt_committer.is_active


@pytest.mark.asyncio
async def test_start_exception_cancelled_during_timed_out_cleanup_rolls_back_manager() -> None:
    class _FailedStartWithStubbornEndSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.end_started = asyncio.Event()
            self.release_end = asyncio.Event()

        async def start_stream(self) -> None:
            self.stream_open = True
            raise RuntimeError("start failed after opening stream")

        async def end_stream(self) -> None:
            self.end_stream_calls += 1
            self.end_started.set()
            while not self.release_end.is_set():
                try:
                    await self.release_end.wait()
                except asyncio.CancelledError:
                    pass
            self.stream_open = False

    stt = _FailedStartWithStubbornEndSTT()
    session = Session(
        _config(
            stt=stt,
            timeout_config=TimeoutConfig(stt_timeout=0.01),
        )
    )
    session._is_running = True
    starting = asyncio.create_task(session._turn_manager._begin_turn("error-cancel-timeout"))
    owned_end: asyncio.Task[None] | None = None

    try:
        await stt.end_started.wait()
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(starting, timeout=0.5)

        assert session._turn_manager.state is TurnManagerState.IDLE
        assert session._turn_manager._current_turn_id is None
        assert session._turn is not None
        [owned_end] = session._runtime_scope.tasks(session._stt_committer.PROVIDER_END_TASK_NAME)
        assert not owned_end.done()
        assert session._runtime_supervisor.survivor_count == 1
    finally:
        stt.release_end.set()
        if owned_end is not None:
            await asyncio.gather(owned_end, return_exceptions=True)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        session._cancellation.reset_turn_state()


@pytest.mark.asyncio
async def test_cancelled_start_cleanup_timeout_rolls_back_manager_and_keeps_survivor(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _PartialStartWithStubbornEndSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.start_started = asyncio.Event()
            self.end_started = asyncio.Event()
            self.release_end = asyncio.Event()

        async def start_stream(self) -> None:
            self.stream_open = True
            self.start_started.set()
            await asyncio.Event().wait()

        async def end_stream(self) -> None:
            self.end_stream_calls += 1
            self.end_started.set()
            while not self.release_end.is_set():
                try:
                    await self.release_end.wait()
                except asyncio.CancelledError:
                    pass
            self.stream_open = False

    stt = _PartialStartWithStubbornEndSTT()
    session = Session(
        _config(
            stt=stt,
            timeout_config=TimeoutConfig(stt_timeout=0.01),
        )
    )
    session._is_running = True
    error_handler_started = asyncio.Event()
    release_error_handler = asyncio.Event()

    async def _resist_error_cancellation(_event: Error) -> None:
        error_handler_started.set()
        while not release_error_handler.is_set():
            try:
                await release_error_handler.wait()
            except asyncio.CancelledError:
                pass

    session.event_bus.subscribe(Error, _resist_error_cancellation)
    starting = asyncio.create_task(session._turn_manager._begin_turn("cancel-timeout"))
    owned_end: asyncio.Task[None] | None = None

    try:
        await stt.start_started.wait()
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting

        assert stt.end_started.is_set()
        assert session._turn_manager.state is TurnManagerState.IDLE
        assert session._turn_manager._current_turn_id is None
        assert session._turn is not None
        assert not session._stt_committer.is_active
        [owned_end] = session._runtime_scope.tasks(session._stt_committer.PROVIDER_END_TASK_NAME)
        assert not owned_end.done()
        assert session._runtime_supervisor.survivor_count == 1

        await asyncio.wait_for(error_handler_started.wait(), timeout=0.5)
        await _await_provider_error_notification_parked(session._stt_committer)
        assert session._stt_committer._provider_error_supervisor.survivor_count == 1

        # The resistant public notification is independently parked and can
        # neither hold manager rollback open nor make force teardown join it.
        await asyncio.wait_for(session.stop(force=True), timeout=1)
        assert session._closed is True
        assert session._stt_committer._provider_error_supervisor.survivor_count == 1
        assert "STT provider Error notification skipped: survivor capacity full" in caplog.text
    finally:
        stt.release_end.set()
        release_error_handler.set()
        if owned_end is not None:
            await asyncio.gather(owned_end, return_exceptions=True)
        await session._stt_committer._provider_error_runtime_scope.drain(suppress_errors=True)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        session._cancellation.reset_turn_state()


@pytest.mark.asyncio
async def test_partial_second_start_failure_closes_new_provider_stream() -> None:
    class _PartialSecondStartFailureSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.start_calls = 0

        async def start_stream(self) -> None:
            self.start_calls += 1
            self.stream_open = True
            if self.start_calls == 2:
                raise RuntimeError("second start failed after opening stream")

    stt = _PartialSecondStartFailureSTT()
    session = Session(_config(stt=stt))
    session._is_running = True

    await session._turn_start.on_turn_started(TurnStarted(turn_id="first"))
    first = session._turn
    assert first is not None
    assert await session._stt_committer.cancel(first) is True
    session._cancellation.reset_turn_state()
    assert stt.end_stream_calls == 1

    await session._turn_start.on_turn_started(TurnStarted(turn_id="second"))

    assert stt.start_calls == 2
    assert stt.end_stream_calls == 2
    assert stt.stream_open is False
    assert session._turn is None
    assert not session._stt_committer.is_active


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["start", "preroll"])
async def test_startup_failure_rejects_public_turn_admission(failure_stage: str) -> None:
    stt = CountingSTT(
        transcript="",
        fail_on_start=failure_stage == "start",
        fail_on_send=failure_stage == "preroll",
    )
    session = Session(_config(stt=stt))
    session._is_running = True
    observed: list[TurnStarted] = []
    session.event_bus.subscribe(TurnStarted, observed.append)
    if failure_stage == "preroll":
        session._turn_manager.on_audio_frame(_chunk())

    await session._turn_manager._begin_turn(f"{failure_stage}-failure")

    assert observed == []
    assert session._turn_manager.state is TurnManagerState.IDLE
    assert session._turn_manager._current_turn_id is None
    assert session._turn is None
    assert not session._stt_committer.is_active
    assert stt.end_stream_calls == 1


@pytest.mark.asyncio
async def test_startup_cleanup_timeout_rejects_publication_until_provider_settles() -> None:
    class _StartupFailureWithStubbornEndSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.start_calls = 0
            self.cleanup_started = asyncio.Event()
            self.release_cleanup = asyncio.Event()

        async def start_stream(self) -> None:
            self.start_calls += 1
            self.stream_open = True
            if self.start_calls == 1:
                raise RuntimeError("start failed after opening stream")

        async def end_stream(self) -> None:
            self.end_stream_calls += 1
            if self.end_stream_calls == 1:
                self.cleanup_started.set()
                while not self.release_cleanup.is_set():
                    try:
                        await self.release_cleanup.wait()
                    except asyncio.CancelledError:
                        pass
                self.stream_open = False
                return
            await super().end_stream()

    stt = _StartupFailureWithStubbornEndSTT()
    session = Session(
        _config(
            stt=stt,
            timeout_config=TimeoutConfig(stt_timeout=0.01),
        )
    )
    session._is_running = True
    observed: list[TurnStarted] = []
    session.event_bus.subscribe(TurnStarted, observed.append)
    owned_end: asyncio.Task[None] | None = None

    try:
        await session._turn_manager._begin_turn("failed-start")

        assert stt.cleanup_started.is_set()
        assert observed == []
        assert session._turn_manager.state is TurnManagerState.IDLE
        assert session._turn_manager._current_turn_id is None
        assert session._turn is not None
        assert not session._stt_committer.is_active
        [owned_end] = session._runtime_scope.tasks(session._stt_committer.PROVIDER_END_TASK_NAME)
        assert not owned_end.done()

        stt.release_cleanup.set()
        await asyncio.wait_for(owned_end, timeout=1)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await session._turn_manager._begin_turn("retry-start")

        assert session._turn_manager.state is TurnManagerState.USER_SPEAKING
        assert session._turn is not None
        assert len(observed) == 1
        assert observed[0].turn_id == session._turn.id
        assert stt.start_calls == 2
    finally:
        stt.release_cleanup.set()
        if owned_end is not None:
            await asyncio.gather(owned_end, return_exceptions=True)
        await session._stt_committer.cancel(session._turn)


@pytest.mark.asyncio
async def test_on_turn_started_start_failure_tears_down_turn() -> None:
    """If ``start_stream`` fails, the turn is fully torn down.

    The turn pointer is reset, STT is marked inactive, no consumer task
    is left pending, and the FSM is returned to IDLE — instead of leaking
    a half-started turn that only the silence timeout could unstick.
    """
    stt = CountingSTT(transcript="hello", fail_on_start=True)
    session = Session(_config(stt=stt))
    session._is_running = True
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    await session._turn_start.on_turn_started(TurnStarted(turn_id="t-fail"))

    assert session._turn is None
    assert not session._stt_committer.is_active
    assert session._stt_committer.stt_task is None
    assert session._turn_manager.state == TurnManagerState.IDLE
    assert any(e.stage == ErrorStage.STT for e in errors)


@pytest.mark.asyncio
async def test_stt_start_failure_does_not_reset_republished_activity() -> None:
    class BlockingStartFailureSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def start_stream(self) -> None:
            self.started.set()
            await self.release.wait()
            raise RuntimeError("late start failure")

    stt = BlockingStartFailureSTT()
    session = Session(_config(stt=stt))
    session._is_running = True
    starting = asyncio.create_task(
        session._turn_start.on_turn_started(TurnStarted(turn_id="reissued-start"))
    )
    await stt.started.wait()
    turn = session._turn
    assert turn is not None

    session._turn_manager._transition(TurnManagerState.IDLE, reason="test", observe=False)
    stt.release.set()
    await starting

    assert session._turn is turn
    assert session._turn_manager.state is TurnManagerState.IDLE
    session._cancellation.reset_turn_state()


@pytest.mark.asyncio
async def test_on_turn_started_preroll_failure_tears_down_and_closes_stream() -> None:
    """A failure while priming pre-roll closes the (open) stream and tears down.

    ``start_stream`` succeeds and opens the stream; the failure occurs
    while feeding pre-roll frames. The except path must close the stream
    via ``end_stream`` and leave no orphaned consumer task — the consumer
    loop is now started only *after* priming succeeds.
    """
    stt = CountingSTT(transcript="hello", fail_on_send=True)
    session = Session(_config(stt=stt))

    # Populate and flush the manager's pre-roll directly. Public manual turns
    # now correctly reject admission until Session.start() marks the lifecycle
    # running; this test drives the private publication path below.
    session._turn_manager.on_audio_frame(_chunk())
    session._turn_manager._flush_pre_roll_into_turn_audio()
    assert session._turn_manager.turn_audio  # pre-roll captured

    session._is_running = True
    await session._turn_start.on_turn_started(TurnStarted(turn_id="t-preroll"))

    assert session._turn is None
    assert not session._stt_committer.is_active
    assert session._stt_committer.stt_task is None
    # The stream that start_stream() opened must be closed on teardown.
    assert stt.end_stream_calls >= 1
    assert stt.stream_open is False
    assert session._turn_manager.state == TurnManagerState.IDLE
