"""The end of the caller's speech: the final transcript, and one turn at a time."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
)
from easycat.audio.format import AudioChunk
from easycat.cancel import CancelToken
from easycat.events import (
    AgentFinal,
    AgentRequestStarted,
    Event,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManagerState, TurnTakingConfig
from easycat.timeouts import TimeoutConfig
from tests.session._session_core_helpers import _make_chunk as _chunk
from tests.session._turn_helpers import CountingSTT, ReplyAgent, _config


@pytest.mark.asyncio
async def test_superseded_turn_ended_drains_before_the_successor_runs() -> None:
    """An ``on_turn_ended`` that resists cancellation does not overlap its successor."""
    session = Session(_config())
    runner = session._turn_runner
    order: list[str] = []
    release = asyncio.Event()

    async def _stubborn_predecessor() -> None:
        order.append("old:start")
        try:
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Cancellation-resistant: finish the unwind on its own terms.
                await asyncio.shield(release.wait())
        finally:
            order.append("old:done")

    predecessor = session._runtime_scope.create_task("on_turn_ended", _stubborn_predecessor())
    session._tts_scheduler.active_turn_task = predecessor
    await asyncio.sleep(0)
    assert order == ["old:start"]

    runner.schedule_turn_ended(TurnEnded(turn_id="t-successor"))
    successor = session._tts_scheduler.active_turn_task
    assert successor is not None and successor is not predecessor

    await asyncio.sleep(0.05)
    assert predecessor.cancelling() or not predecessor.done()
    # The successor is parked on the drain, so nothing ran past it.
    assert not successor.done()
    assert order == ["old:start"]

    release.set()
    await asyncio.wait_for(successor, timeout=2)

    assert order == ["old:start", "old:done"]
    assert predecessor.done()


@pytest.mark.asyncio
async def test_superseded_turn_ended_drains_the_whole_chain() -> None:
    """A third TurnEnded must still wait on the first, stuck predecessor.

    A drains slowly; B is created and parks on A; a third ``TurnEnded``
    cancels B. B's own wait ends with ``CancelledError`` immediately, which
    says nothing about A — so draining only the handle just replaced would
    let C run while A is still going.
    """
    session = Session(_config())
    runner = session._turn_runner
    order: list[str] = []
    release_a = asyncio.Event()

    async def _stubborn_a() -> None:
        # Resists *every* cancellation until released: the chain cancels A
        # once per superseding TurnEnded.
        order.append("a:start")
        waiter = asyncio.ensure_future(release_a.wait())
        try:
            while not release_a.is_set():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    continue
        finally:
            waiter.cancel()
            order.append("a:done")

    task_a = session._runtime_scope.create_task("on_turn_ended", _stubborn_a())
    session._tts_scheduler.active_turn_task = task_a
    await asyncio.sleep(0)
    assert order == ["a:start"]

    # Second TurnEnded: B is created and parks draining A.
    runner.schedule_turn_ended(TurnEnded(turn_id="t-b"))
    task_b = session._tts_scheduler.active_turn_task
    assert task_b is not None and task_b is not task_a
    await asyncio.sleep(0.02)
    assert not task_b.done()

    # Third TurnEnded: B is cancelled, C must still inherit A.
    runner.schedule_turn_ended(TurnEnded(turn_id="t-c"))
    task_c = session._tts_scheduler.active_turn_task
    assert task_c is not None and task_c not in (task_a, task_b)

    try:
        await asyncio.sleep(0.05)
        assert task_b.done()
        # C is parked on A, which is still running.
        assert not task_c.done()
        assert order == ["a:start"]
    finally:
        # Always release, so a regression fails on the assertion rather than
        # hanging the suite on a task that never unwinds.
        release_a.set()

    await asyncio.wait_for(task_c, timeout=2)
    assert order == ["a:start", "a:done"]


@pytest.mark.asyncio
async def test_superseded_turn_ended_drain_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A predecessor that never unwinds must not stall the live turn forever."""
    monkeypatch.setattr(
        "easycat.session._turn_runner.SESSION_TURN_ENDED_PREDECESSOR_DRAIN_TIMEOUT_S", 0.02
    )
    session = Session(_config())
    runner = session._turn_runner
    never_released = asyncio.Event()

    async def _uncancellable_predecessor() -> None:
        # One long-lived inner waiter, cancelled on the way out: a fresh
        # ``shield(sleep(...))`` per iteration would strand orphan tasks that
        # outlive the test and trip the suite's task-leak detector.
        waiter = asyncio.ensure_future(never_released.wait())
        try:
            while not never_released.is_set():
                try:
                    await asyncio.shield(waiter)
                except asyncio.CancelledError:
                    continue
        finally:
            waiter.cancel()

    predecessor = session._runtime_scope.create_task("on_turn_ended", _uncancellable_predecessor())
    session._tts_scheduler.active_turn_task = predecessor
    await asyncio.sleep(0)

    with caplog.at_level(logging.WARNING, logger="easycat.session._turn_runner"):
        runner.schedule_turn_ended(TurnEnded(turn_id="t-successor"))
        successor = session._tts_scheduler.active_turn_task
        assert successor is not None
        await asyncio.wait_for(successor, timeout=2)

    assert "did not unwind" in caplog.text
    never_released.set()
    predecessor.cancel()
    await asyncio.gather(predecessor, return_exceptions=True)


@pytest.mark.asyncio
async def test_transcript_finalize_rechecks_identity_after_inflight_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session(_config())
    runner = session._turn_runner
    turn = TurnContext("reissued-during-stt-drain", CancelToken())
    turn.append_stt_segment("ready")
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
    identity = session._turn_lifecycle.capture_identity()
    activity = session._turn_manager.capture_activity()
    drain_started = asyncio.Event()
    release_drain = asyncio.Event()

    async def _block_inflight_commit() -> None:
        drain_started.set()
        await release_drain.wait()

    await_pending = AsyncMock(return_value=True)
    monkeypatch.setattr(session._stt_committer, "await_inflight_commit", _block_inflight_commit)
    monkeypatch.setattr(session._stt_committer, "await_pending", await_pending)
    finalizing = asyncio.create_task(
        runner._finalize_turn_transcript(
            turn,
            identity=identity,
            activity=activity,
        )
    )
    await drain_started.wait()

    session._turn = turn
    release_drain.set()

    assert await finalizing == ""
    await_pending.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_stt_timeout_closes_stream_before_successor_start() -> None:
    """A timed-out pending final cannot leave the old stream open."""

    class StrictSTT(CountingSTT):
        async def start_stream(self) -> None:
            if self.stream_open:
                raise RuntimeError("second start while prior stream is open")
            await super().start_stream()

    stt = StrictSTT(transcript="")
    session = Session(_config(stt=stt, timeout_config=TimeoutConfig(stt_timeout=0.01)))
    session._is_running = True
    runner = session._turn_runner

    await session._turn_start.on_turn_started(TurnStarted(turn_id="first"))
    first = session._turn
    assert first is not None
    assert stt.stream_open
    first.pending_stt_segment_futures.append(asyncio.get_running_loop().create_future())

    await runner.handle_end_of_speech(turn=first)

    assert session._turn is None
    assert not stt.stream_open
    assert stt.end_stream_calls == 1
    assert session._stt_committer.stt_task is None

    await session._turn_start.on_turn_started(TurnStarted(turn_id="second"))
    assert session._turn is not None
    await session._stt_committer.cancel(session._turn)


@pytest.mark.asyncio
async def test_vad_stop_commit_waits_for_stop_frame_stt_send() -> None:  # noqa: C901
    """A zero-delay segment commit cannot overlap the stop frame's input write."""

    class ScriptVAD:
        def __init__(self) -> None:
            self.calls = 0

        async def process(self, _chunk: AudioChunk) -> AsyncIterator[Event]:
            self.calls += 1
            if self.calls == 1:
                yield VADStartSpeaking()
            elif self.calls == 2:
                yield VADStopSpeaking()

        def configure(self, **_kwargs: object) -> None:
            pass

    class RaceSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.send_count = 0
            self.commit_calls = 0
            self.send_busy = False
            self.send_started = asyncio.Event()
            self.release_send = asyncio.Event()
            self.commit_raced = asyncio.Event()

        async def send_audio(self, chunk: AudioChunk) -> None:
            _ = chunk
            self.send_count += 1
            if self.send_count == 2:
                self.send_busy = True
                self.send_started.set()
                await self.release_send.wait()
                self.send_busy = False

        async def commit_segment(self) -> bool:
            self.commit_calls += 1
            if self.send_busy:
                self.commit_raced.set()
            return False

    stt = RaceSTT()
    session = Session(
        _config(
            stt=stt,
            vad=ScriptVAD(),
            turn_taking=TurnTakingConfig(
                end_of_turn_silence_ms=10_000,
                stt_segment_silence_ms=0,
            ),
        )
    )
    session._is_running = True
    chunk = _chunk()
    processing_stop: asyncio.Task[None] | None = None
    try:
        await session._audio_router._process_chunk(chunk)
        processing_stop = asyncio.create_task(session._audio_router._process_chunk(chunk))
        await asyncio.wait_for(stt.send_started.wait(), timeout=1)
        await asyncio.sleep(0)

        assert not stt.commit_raced.is_set()

        stt.release_send.set()
        await processing_stop
        pause_commit = session._stt_committer._pause_commit_task
        assert pause_commit is not None
        await pause_commit
        await session._stt_committer.await_inflight_commit()

        assert stt.commit_calls == 1
        assert not stt.commit_raced.is_set()
    finally:
        stt.release_send.set()
        if processing_stop is not None and not processing_stop.done():
            await processing_stop
        await session._stt_committer.cancel(session._turn)
        await session._turn_manager.shutdown()


@pytest.mark.asyncio
async def test_vad_stop_updates_turn_state_when_stop_frame_stt_send_fails() -> None:
    class FailSecondSendSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.send_calls = 0

        async def send_audio(self, chunk: AudioChunk) -> None:
            _ = chunk
            self.send_calls += 1
            if self.send_calls == 2:
                raise RuntimeError("STT send_audio failed")

    stt = FailSecondSendSTT()
    session = Session(
        _config(
            stt=stt,
            turn_taking=TurnTakingConfig(
                end_of_turn_silence_ms=10_000,
                stt_segment_silence_ms=10_000,
            ),
        )
    )
    session._is_running = True
    stops: list[VADStopSpeaking] = []
    session.event_bus.subscribe(VADStopSpeaking, stops.append)
    chunk = _chunk()

    try:
        await session._audio_router._process_chunk(chunk)
        with pytest.raises(RuntimeError, match="STT send_audio failed"):
            await session._audio_router._process_chunk(chunk)

        assert len(stops) == 1
        assert session._turn_manager.state is TurnManagerState.USER_PAUSED
    finally:
        await session._stt_committer.cancel(session._turn)
        await session._turn_manager.shutdown()


@pytest.mark.asyncio
async def test_vad_events_after_stop_preserve_order_behind_stt_send() -> None:
    class StopThenStartVAD:
        def __init__(self) -> None:
            self.calls = 0

        async def process(self, _chunk: AudioChunk) -> AsyncIterator[Event]:
            self.calls += 1
            if self.calls == 1:
                yield VADStartSpeaking()
            elif self.calls == 2:
                yield VADStopSpeaking()
                yield VADStartSpeaking()

        def configure(self, **_kwargs: object) -> None:
            pass

    order: list[str] = []

    class OrderingSTT(CountingSTT):
        async def send_audio(self, chunk: AudioChunk) -> None:
            _ = chunk
            order.append("send")

    session = Session(
        _config(
            stt=OrderingSTT(transcript=""),
            vad=StopThenStartVAD(),
            turn_taking=TurnTakingConfig(
                end_of_turn_silence_ms=10_000,
                stt_segment_silence_ms=10_000,
            ),
        )
    )
    session._is_running = True
    session.event_bus.subscribe(VADStopSpeaking, lambda _event: order.append("stop"))
    session.event_bus.subscribe(VADStartSpeaking, lambda _event: order.append("start"))
    chunk = _chunk()

    try:
        await session._audio_router._process_chunk(chunk)
        order.clear()

        await session._audio_router._process_chunk(chunk)

        assert order == ["send", "stop", "start"]
        assert session._turn_manager.state is TurnManagerState.USER_SPEAKING
    finally:
        await session._stt_committer.cancel(session._turn)
        await session._turn_manager.shutdown()


@pytest.mark.asyncio
async def test_handle_end_of_speech_dispatches_agent_with_transcript() -> None:
    """A non-empty transcript should produce AgentFinal via the streaming path."""
    session = Session(_config())
    started: list[AgentRequestStarted] = []
    finals: list[AgentFinal] = []
    session.event_bus.subscribe(AgentRequestStarted, lambda e: started.append(e))
    session.event_bus.subscribe(AgentFinal, lambda e: finals.append(e))

    runner = session._turn_runner
    session._turn = TurnContext("turn-x", CancelToken())
    session._turn.append_stt_segment("hello world")
    await runner.handle_end_of_speech(turn=session._turn)

    assert len(started) == 1
    assert started[0].session_id == session.session_id
    assert started[0].turn_id == "turn-x"
    assert len(finals) == 1
    assert finals[0].text == "Reply."


@pytest.mark.asyncio
async def test_committed_transcript_overlaps_stt_close_with_agent() -> None:
    """A provider-confirmed transcript must not wait for stream shutdown."""

    class BlockingCloseSTT(CountingSTT):
        def __init__(self) -> None:
            super().__init__(transcript="")
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()

        async def end_stream(self) -> None:
            self.end_stream_calls += 1
            self.close_started.set()
            await self.release_close.wait()
            self.stream_open = False

    class StartedAgent(ReplyAgent):
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            self.started.set()
            yield AgentBridgeEvent(kind="text_delta", text="Reply.")
            yield AgentBridgeEvent(kind="done", text="Reply.")

    stt = BlockingCloseSTT()
    agent = StartedAgent()
    session = Session(_config(stt=stt, agent=agent))
    turn = TurnContext("turn-committed", CancelToken())
    turn.append_stt_segment("hello")
    session._turn = turn
    session._stt_committer.mark_active()

    run_task = asyncio.create_task(session._turn_runner.handle_end_of_speech(turn=turn))
    await asyncio.wait_for(agent.started.wait(), timeout=0.5)

    assert stt.close_started.is_set()
    assert not stt.release_close.is_set()
    assert not run_task.done()

    stt.release_close.set()
    await asyncio.wait_for(run_task, timeout=0.5)
    assert stt.end_stream_calls == 1


@pytest.mark.asyncio
async def test_committed_transcript_fast_path_requires_no_pending_work_or_journal() -> None:
    stt = CountingSTT(transcript="")
    session = Session(_config(stt=stt))
    turn = TurnContext("turn-pending", CancelToken())
    turn.append_stt_segment("hello")
    pending = asyncio.get_running_loop().create_future()
    turn.pending_stt_segment_futures.append(pending)
    session._turn = turn
    session._stt_committer.mark_active()

    transcript, close_task = session._turn_runner._take_committed_transcript(turn)

    assert transcript == ""
    assert close_task is None
    assert session._stt_committer.is_active

    pending.set_result("hello")
    turn.pending_stt_segment_futures.clear()
    journaled = Session(_config(stt=CountingSTT(transcript=""), journal=InMemoryRingBuffer()))
    journaled_turn = TurnContext("turn-journaled", CancelToken())
    journaled_turn.append_stt_segment("hello")
    journaled._turn = journaled_turn
    journaled._stt_committer.mark_active()

    transcript, close_task = journaled._turn_runner._take_committed_transcript(journaled_turn)

    assert transcript == ""
    assert close_task is None
    assert journaled._stt_committer.is_active


@pytest.mark.asyncio
async def test_on_turn_ended_rejects_same_state_activity_republication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session(_config())
    runner = session._turn_runner
    turn = TurnContext("turn-processing-reissued", CancelToken())
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
    identity = session._turn_lifecycle.capture_identity()
    activity = session._turn_manager.capture_activity()
    handle_end_of_speech = AsyncMock()
    monkeypatch.setattr(runner, "handle_end_of_speech", handle_end_of_speech)

    session._turn_manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
    await runner.on_turn_ended(
        TurnEnded(turn_id=turn.id),
        identity,
        activity,
    )

    handle_end_of_speech.assert_not_awaited()
