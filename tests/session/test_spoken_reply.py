"""The agent's reply is spoken while it is written, and the turn is settled after it."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
)
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.cancel import CancelToken
from easycat.events import (
    AgentDelta,
    AgentFinal,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Error,
    ErrorStage,
    Event,
    EventBus,
    SessionActionFailed,
    TTSAudio,
    TTSEvent,
    TTSEventType,
)
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecordKind
from easycat.session._session import Session
from easycat.session._spoken_reply import _Reply
from easycat.session._tts_synthesizer import TTSSynthResult
from easycat.session._turn_context import TurnContext
from easycat.session.actions import SessionActions
from easycat.session.turn_manager import TurnManagerState
from easycat.timeouts import AgentTimeoutError, TimeoutConfig
from easycat.tts.input import TTSInput
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeTTS
from tests.session._session_core_helpers import _make_chunk as _chunk
from tests.session._turn_helpers import ReplyAgent, _config


class _FailingStreamingAgent(_TestBridgeBase):
    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        yield AgentBridgeEvent(kind="text_delta", text="")
        raise RuntimeError("agent unavailable")


class _QuietStreamingAgent(_TestBridgeBase):
    """Ends the turn without speaking (e.g. a silent tool-only reply)."""

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        yield AgentBridgeEvent(kind="done", text="")


@pytest.mark.asyncio
async def test_run_streaming_agent_happy_path_emits_final_and_synthesizes() -> None:
    tts = FakeTTS()
    session = Session(_config(tts=tts))
    finals: list[AgentFinal] = []
    deltas: list[AgentDelta] = []
    session.event_bus.subscribe(AgentFinal, lambda e: finals.append(e))
    session.event_bus.subscribe(AgentDelta, lambda e: deltas.append(e))

    session._turn = TurnContext("turn-happy", CancelToken())
    await session._spoken_reply.run("hello", token=None)

    assert [delta.text for delta in deltas] == ["Reply."]
    assert len(finals) == 1
    assert finals[0].text == "Reply."
    assert tts.synthesized_texts == ["Reply."]


@pytest.mark.asyncio
async def test_done_only_agent_releases_first_tts_payload_gate() -> None:
    class DoneOnlyAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            yield AgentBridgeEvent(kind="done", text="Done only.")

    tts = FakeTTS()
    session = Session(_config(agent=DoneOnlyAgent(), tts=tts))
    session._turn = TurnContext("turn-done-only", CancelToken())

    await asyncio.wait_for(session._spoken_reply.run("hello", token=None), timeout=0.5)

    assert tts.synthesized_texts == ["Done only."]


@pytest.mark.asyncio
async def test_run_streaming_agent_ignores_independently_cancelled_tts_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session(_config())
    session._turn = TurnContext("turn-cancelled-tts", CancelToken())

    async def _cancel_tts_consumer(_st: _Reply) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(session._spoken_reply, "_consume_tts_payloads", _cancel_tts_consumer)

    await session._spoken_reply.run("hello", token=None)


@pytest.mark.asyncio
async def test_stale_tts_settlement_preserves_successor_turn() -> None:
    session = Session(_config())
    old_turn = TurnContext("turn-before-barge-in", CancelToken())
    session._turn = old_turn
    state = _Reply(
        turn=old_turn,
        identity=session._turn_lifecycle.capture_identity(),
        activity=session._turn_manager.capture_activity(),
        token=old_turn.cancel_token,
        queue=asyncio.Queue(),
    )
    state.synth_started = True
    state.playback_started = False
    state.gated = False
    state.agent_output_settled.set()

    successor = TurnContext("turn-after-barge-in", CancelToken())
    session._turn = successor
    session._turn_manager._transition(TurnManagerState.USER_SPEAKING, reason="test", observe=False)

    await session._spoken_reply._settle_turn_after_tts(state)

    assert session._turn is successor
    assert session._turn_lifecycle.generation == successor.generation
    assert not successor.cancel_token.is_cancelled
    assert session._turn_manager.state == TurnManagerState.USER_SPEAKING


@pytest.mark.asyncio
async def test_stale_tts_settlement_rejects_same_object_republication() -> None:
    session = Session(_config())
    turn = TurnContext("turn-reissued", CancelToken())
    session._turn = turn
    state = _Reply(
        turn=turn,
        identity=session._turn_lifecycle.capture_identity(),
        activity=session._turn_manager.capture_activity(),
        token=turn.cancel_token,
        queue=asyncio.Queue(),
    )
    state.synth_started = True
    state.playback_started = False
    state.agent_output_settled.set()

    session._turn = turn
    session._turn_manager._transition(TurnManagerState.USER_SPEAKING, reason="test", observe=False)

    await session._spoken_reply._settle_turn_after_tts(state)

    assert session._turn is turn
    assert session._turn_manager.state == TurnManagerState.USER_SPEAKING


@pytest.mark.asyncio
async def test_stale_tts_settlement_rejects_same_state_activity_republication() -> None:
    session = Session(_config())
    turn = TurnContext("turn-activity-reissued", CancelToken())
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.BOT_SPEAKING, reason="test", observe=False)
    state = _Reply(
        turn=turn,
        identity=session._turn_lifecycle.capture_identity(),
        activity=session._turn_manager.capture_activity(),
        token=turn.cancel_token,
        queue=asyncio.Queue(),
    )
    state.synth_started = True
    state.playback_started = True
    state.agent_output_settled.set()

    session._turn_manager._transition(TurnManagerState.BOT_SPEAKING, reason="test", observe=False)
    await session._spoken_reply._settle_turn_after_tts(state)

    assert session._turn is turn
    assert session._turn_manager.state is TurnManagerState.BOT_SPEAKING


@pytest.mark.asyncio
async def test_tts_result_does_not_stamp_republished_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session(_config())
    turn = TurnContext("reissued-during-tts", CancelToken())
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.BOT_SPEAKING, reason="test", observe=False)
    state = _Reply(
        turn=turn,
        identity=session._turn_lifecycle.capture_identity(),
        activity=session._turn_manager.capture_activity(),
        token=turn.cancel_token,
        queue=asyncio.Queue(),
    )
    state.synth_started = True
    state.queue.put_nowait(TTSInput("Reply."))
    state.queue.put_nowait(None)
    synthesis_started = asyncio.Event()
    release_synthesis = asyncio.Event()

    async def _synthesize(
        _payload: TTSInput,
        _token: CancelToken | None,
        *,
        is_active: object,
        progress: TTSSynthResult,
    ) -> TTSSynthResult:
        _ = is_active, progress
        synthesis_started.set()
        await release_synthesis.wait()
        return TTSSynthResult(first_audio_time=123.0)

    monkeypatch.setattr(session._tts_scheduler.synthesizer, "synthesize", _synthesize)
    consuming = asyncio.create_task(session._spoken_reply._synthesize_queued_payloads(state))
    await synthesis_started.wait()

    session._turn = turn
    release_synthesis.set()
    await consuming

    assert turn.first_tts_audio_time is None


@pytest.mark.asyncio
async def test_run_streaming_agent_action_drain_triggers_stop() -> None:
    """A drained EndCallAction must call ``session.stop()`` once."""
    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(_config(session_actions=actions))
    session.stop = AsyncMock()
    session._turn = TurnContext("turn-stop", CancelToken())

    await session._spoken_reply.run("hello", token=None)

    session.stop.assert_awaited_once()
    # The speaking path must settle the queue exactly once: pinning these here
    # catches a quiet-turn drain that is widened until it also fires after
    # ``finalize_speaking_turn`` already ran.
    assert not actions.has_pending
    assert not actions.no_interrupt


@pytest.mark.asyncio
async def test_run_streaming_agent_quiet_turn_still_drains_actions() -> None:
    """A queued action must still run when the agent speaks no text at all.

    ``_settle_turn_after_tts`` only drains queued ``SessionActions`` (and
    clears a stuck ``no_interrupt`` guard) through the ``st.synth_started``
    branch, which requires a TTS payload to have actually been queued. An
    agent that ends the call via a tool without also speaking a final line
    (``invoke`` yields no ``text_delta``, only an empty ``done``) never
    queues TTS audio, so ``synth_started`` stays ``False`` and the fallback
    path in ``run_streaming_agent`` only resets turn-manager state -- the
    pending ``end_call`` action, and its ``no_interrupt=True`` barge-in
    guard, were silently orphaned forever.
    """
    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(_config(agent=_QuietStreamingAgent(), session_actions=actions))
    session.stop = AsyncMock()
    session._turn = TurnContext("turn-quiet", CancelToken())

    result = await session._spoken_reply.run("hello", token=None)

    assert result == ""
    session.stop.assert_awaited_once()
    assert not actions.has_pending
    assert not actions.no_interrupt


@pytest.mark.asyncio
async def test_run_streaming_agent_quiet_turn_drains_transfer_call() -> None:
    """The quiet-turn drain is not ``end_call``-specific."""
    actions = SessionActions()
    actions.transfer_call("+15550001111", reason="escalate")
    session = Session(_config(agent=_QuietStreamingAgent(), session_actions=actions))
    session._turn = TurnContext("turn-quiet-transfer", CancelToken())

    await session._spoken_reply.run("hello", token=None)

    assert not actions.has_pending
    assert not actions.no_interrupt


@pytest.mark.asyncio
async def test_run_streaming_agent_cancelled_quiet_turn_fences_actions() -> None:
    """A *cancelled* quiet turn drops its actions instead of running them.

    The requesting turn was cancelled, so its ``end_call`` intent is stale:
    a caller who just barged in must not have the call ended on them. The
    queue is fenced with a ``SessionActionFailed`` record per action, and the
    barge-in guard is released all the same.
    """
    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(_config(agent=_QuietStreamingAgent(), session_actions=actions))
    session.stop = AsyncMock()
    failed: list[SessionActionFailed] = []
    session.event_bus.subscribe(SessionActionFailed, failed.append)
    token = CancelToken()
    token.cancel()
    session._turn = TurnContext("turn-quiet-cancelled", token)

    await session._spoken_reply.run("hello", token=token)

    session.stop.assert_not_awaited()
    assert not actions.has_pending
    assert not actions.no_interrupt
    assert [event.error for event in failed] == [
        "session action dropped: turn ended without speaking"
    ]


@pytest.mark.asyncio
async def test_run_streaming_agent_suppressed_playback_still_drains_actions() -> None:
    """A spoken turn whose playback was suppressed still settles its actions.

    Suppression is not cancellation, so the action runs, as it does after a
    quiet turn.
    """
    suppressed = asyncio.Event()

    class _SuppressedStreamingAgent(_TestBridgeBase):
        """Speaks only after playback suppression is in effect."""

        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            await suppressed.wait()
            yield AgentBridgeEvent(kind="text_delta", text="Goodbye. ")
            yield AgentBridgeEvent(kind="done", text="Goodbye. ")

    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(
        _config(agent=_SuppressedStreamingAgent(), session_actions=actions),
    )
    session.stop = AsyncMock()
    session._turn = TurnContext("turn-suppressed-action", CancelToken())

    turn_task = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    await asyncio.sleep(0)
    await session.cancel_tts_playback()
    assert session._tts_scheduler.is_playback_suppressed is True
    suppressed.set()

    await asyncio.wait_for(turn_task, timeout=10)

    session.stop.assert_awaited_once()
    assert not actions.has_pending
    assert not actions.no_interrupt


@pytest.mark.asyncio
async def test_agent_failure_fallback_keeps_turn_owned_until_tts_settles() -> None:
    tts = FakeTTS()
    session = Session(
        _config(
            agent=_FailingStreamingAgent(),
            tts=tts,
            on_agent_failure="Please try again.",
        )
    )
    turn = TurnContext("turn-fallback", CancelToken())
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
    lifecycle: list[str] = []

    async def _record_started(_event: BotStartedSpeaking) -> None:
        assert session._turn is turn
        assert session._turn_manager.state == TurnManagerState.BOT_SPEAKING
        lifecycle.append("started")

    async def _record_audio(_event: TTSAudio) -> None:
        assert session._turn is turn
        assert session._turn_manager.state == TurnManagerState.BOT_SPEAKING
        lifecycle.append("audio")

    session.event_bus.subscribe(BotStartedSpeaking, _record_started)
    session.event_bus.subscribe(TTSAudio, _record_audio)
    session.event_bus.subscribe(
        BotStoppedSpeaking,
        lambda _event: lifecycle.append("stopped"),
    )

    await session._spoken_reply.run("hello", turn.cancel_token)

    assert tts.synthesized_texts == ["Please try again."]
    assert lifecycle == ["started", "audio", "stopped"]
    assert session._turn is None
    assert session._turn_manager.state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_agent_failure_fallback_respects_playback_suppression() -> None:
    tts = FakeTTS()
    session = Session(
        _config(
            agent=_FailingStreamingAgent(),
            tts=tts,
            on_agent_failure="Please try again.",
        )
    )
    turn = TurnContext("turn-suppressed-fallback", CancelToken())
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
    session._tts_scheduler.set_playback_suppressed(True)

    await session._spoken_reply.run("hello", turn.cancel_token)

    assert tts.synthesized_texts == []


class _Gate:
    """Stateful classification gate: buffering until flushed."""

    def __init__(self) -> None:
        self.buffering = True

    def __call__(self) -> bool:
        return self.buffering


@pytest.mark.asyncio
async def test_agent_failure_fallback_respects_classification_gate() -> None:
    gate = _Gate()
    tts = FakeTTS()
    session = Session(
        _config(
            agent=_FailingStreamingAgent(),
            tts=tts,
            audio_gate=gate,
            on_agent_failure="Please try again.",
        )
    )
    turn = TurnContext("turn-gated-fallback", CancelToken())
    session._turn = turn
    session._turn_manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
    audio_events: list[TTSAudio] = []
    lifecycle: list[str] = []
    session.event_bus.subscribe(TTSAudio, lambda event: audio_events.append(event))
    session.event_bus.subscribe(
        BotStartedSpeaking,
        lambda _event: lifecycle.append("started"),
    )
    session.event_bus.subscribe(
        BotStoppedSpeaking,
        lambda _event: lifecycle.append("stopped"),
    )

    await session._spoken_reply.run("hello", turn.cancel_token)

    assert tts.synthesized_texts == ["Please try again."]
    assert len(audio_events) == 1
    assert session._outbound_queue.empty()
    assert lifecycle == []
    assert session._turn is turn
    assert session._turn_manager.state == TurnManagerState.IDLE
    assert not turn.cancel_token.is_cancelled


class _GateFlushingTTS(FakeTTS):
    """Flips the gate to flushed right after synthesizing a payload.

    Models the answering-machine/human classifier completing mid-turn:
    ``_is_gated()`` is True when the first TTS payload is snapshotted but
    False by the time the post-loop branch runs.
    """

    def __init__(self, gate: _Gate) -> None:
        super().__init__()
        self._gate = gate

    async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
        async for event in super().synthesize(payload):
            yield event
        self._gate.buffering = False


@pytest.mark.asyncio
async def test_gated_opener_preserves_turn_when_gate_flushes_mid_synthesis() -> None:
    """Regression: a gated opener whose gate flushes mid-synthesis must
    keep ``session._turn`` alive for gated-replay mark accounting.

    ``_process_tts`` snapshots ``gated`` at first-payload time; re-reading
    ``_is_gated()`` live in the post-loop branch would (after the gate
    flushed) take the ``_reset_turn_state()`` path and null the turn
    pointer the gated replay still needs.
    """
    gate = _Gate()
    tts = _GateFlushingTTS(gate)
    session = Session(_config(tts=tts, audio_gate=gate))
    turn = TurnContext("turn-gated", CancelToken())
    session._turn = turn

    await session._spoken_reply.run("hello", token=None)

    assert tts.synthesized_texts == ["Reply."]  # synthesis ran while gated
    assert gate.buffering is False  # gate flushed mid/post synthesis
    # The turn pointer must survive for gated replay mark accounting.
    assert session._turn is turn


class _CancelMidStreamAgent(_TestBridgeBase):
    """Streams a delta and waits forever — barge-in is observed when cancelled."""

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder
        yield AgentBridgeEvent(kind="text_delta", text="Hello. ")
        while True:
            if cancel_token and cancel_token.is_cancelled:
                return
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_barge_in_cancels_streaming_agent() -> None:
    """A cancel-token cancel mid-stream tears down both agent and TTS tasks."""
    tts = FakeTTS()
    session = Session(_config(agent=_CancelMidStreamAgent(), tts=tts))
    token = CancelToken()
    session._turn = TurnContext("turn-barge", token)

    seen: list[object] = []
    session.event_bus.subscribe(AgentDelta, seen.append)
    session.event_bus.subscribe(AgentFinal, seen.append)
    before = asyncio.all_tasks()

    task = asyncio.create_task(session._spoken_reply.run("hello", token=token))
    # Let the agent stream a bit.
    await asyncio.sleep(0.05)
    token.cancel()
    await task
    heard = len(seen)
    await asyncio.sleep(0.05)

    # Nothing more is said, and no task of the turn is left behind.
    assert heard > 0
    assert len(seen) == heard
    assert tts.synthesized_texts == ["Hello. "]
    assert asyncio.all_tasks() - before == set()


class _RaisingAgent(_TestBridgeBase):
    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        raise RuntimeError("boom")
        yield  # pragma: no cover


class _FailingAfterDeltaAgent(_TestBridgeBase):
    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        yield AgentBridgeEvent(kind="text_delta", text="Hello.")
        await asyncio.sleep(0)
        raise RuntimeError("agent failed after delta")


class _FailingTTS(FakeTTS):
    async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
        self.synthesized_texts.append(payload.text)
        raise RuntimeError("tts failed")
        yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())  # pragma: no cover


@pytest.mark.asyncio
async def test_agent_failure_emits_error_event() -> None:
    session = Session(_config(agent=_RaisingAgent()))
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    session._turn = TurnContext("turn-err", CancelToken())
    await session._spoken_reply.run("hello", token=None)

    assert any(e.stage == ErrorStage.AGENT for e in errors)


@pytest.mark.asyncio
async def test_tts_streaming_failure_emits_error_event() -> None:
    session = Session(_config(tts=_FailingTTS()))
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    session._turn = TurnContext("turn-tts-err", CancelToken())
    await session._spoken_reply.run("hello", token=None)

    assert any(e.stage == ErrorStage.TTS for e in errors)


@pytest.mark.asyncio
async def test_tts_lifecycle_failure_finishes_bot_speaking_turn() -> None:
    session = Session(_config())

    async def _fail_after_bot_start(_event: BotStartedSpeaking) -> None:
        raise RuntimeError("bot start handler failed")

    session.event_bus.subscribe(BotStartedSpeaking, _fail_after_bot_start)
    session._turn = TurnContext("turn-bot-start-err", CancelToken())

    await session._spoken_reply.run("hello", token=None)

    assert session._turn_manager.state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_agent_and_tts_streaming_failures_emit_pipeline_exception_group() -> None:
    session = Session(_config(agent=_FailingAfterDeltaAgent(), tts=_FailingTTS()))
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    session._turn = TurnContext("turn-group-err", CancelToken())
    await session._spoken_reply.run("hello", token=None)

    groups = [
        e.exception
        for e in errors
        if e.stage == ErrorStage.PIPELINE and isinstance(e.exception, ExceptionGroup)
    ]
    assert groups, errors
    group = groups[0]
    assert [type(exc).__name__ for exc in group.exceptions] == ["RuntimeError", "RuntimeError"]
    assert [str(exc) for exc in group.exceptions] == [
        "agent failed after delta",
        "tts failed",
    ]
    assert "stage=agent" in getattr(group.exceptions[0], "__notes__", [])
    assert "stage=tts" in getattr(group.exceptions[1], "__notes__", [])


@pytest.mark.asyncio
async def test_tts_consumer_starts_before_agent_consumer() -> None:
    """The TTS consumer must observe ``BotStartedSpeaking`` before AgentFinal."""
    started: list[str] = []

    session = Session(_config())
    session.event_bus.subscribe(BotStartedSpeaking, lambda _e: started.append("bot"))
    session.event_bus.subscribe(AgentFinal, lambda _e: started.append("final"))

    session._turn = TurnContext("turn-ord", CancelToken())
    await session._spoken_reply.run("hello", token=None)
    # The TTS consumer fires bot_started_speaking on the first non-cancelled
    # payload, which happens before the agent's final event is emitted.
    assert "bot" in started
    assert started.index("bot") < started.index("final")


@pytest.mark.asyncio
async def test_first_tts_provider_overlaps_agent_delta_handler() -> None:
    class StartSignalingTTS(FakeTTS):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()

        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            self.started.set()
            async for event in super().synthesize(payload):
                yield event

    tts = StartSignalingTTS()
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    order: list[str] = []
    session = Session(_config(tts=tts))

    async def _slow_delta_handler(_event: AgentDelta) -> None:
        handler_started.set()
        await release_handler.wait()
        order.append("agent_delta")

    session.event_bus.subscribe(AgentDelta, _slow_delta_handler)
    session.event_bus.subscribe(BotStartedSpeaking, lambda _event: order.append("bot_started"))
    session._turn = TurnContext("turn-overlap-delta", CancelToken())

    run_task = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    try:
        await asyncio.wait_for(handler_started.wait(), timeout=0.5)
        await asyncio.wait_for(tts.started.wait(), timeout=0.5)
        assert order == []
    finally:
        release_handler.set()

    await asyncio.wait_for(run_task, timeout=0.5)
    assert order[:2] == ["agent_delta", "bot_started"]


@pytest.mark.asyncio
async def test_first_tts_lifecycle_rechecks_identity_after_delta_handler() -> None:
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    bot_started: list[BotStartedSpeaking] = []
    session = Session(_config())
    turn = TurnContext("reissued-during-first-tts-lifecycle", CancelToken())
    session._turn = turn

    async def _block_delta(_event: AgentDelta) -> None:
        handler_started.set()
        await release_handler.wait()

    session.event_bus.subscribe(AgentDelta, _block_delta)
    session.event_bus.subscribe(BotStartedSpeaking, bot_started.append)
    running = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    await handler_started.wait()

    session._turn = turn
    release_handler.set()
    await running

    assert bot_started == []
    assert session._turn_manager.state is TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_voice_stream_suppresses_output_yielded_after_identity_republication() -> None:
    class DelayedDeltaAgent(_TestBridgeBase):
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            self.started.set()
            await self.release.wait()
            yield AgentBridgeEvent(kind="text_delta", text="stale")
            yield AgentBridgeEvent(kind="done", text="stale")

    agent = DelayedDeltaAgent()
    tts = FakeTTS()
    session = Session(_config(agent=agent, tts=tts))
    turn = TurnContext("reissued-before-agent-delta", CancelToken())
    session._turn = turn
    output: list[Event] = []
    session.event_bus.subscribe(AgentDelta, output.append)
    session.event_bus.subscribe(AgentFinal, output.append)
    running = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    await agent.started.wait()

    session._turn = turn
    agent.release.set()

    assert await running == ""
    assert output == []
    assert tts.synthesized_texts == []


@pytest.mark.asyncio
async def test_first_tts_provider_starts_before_terminal_agent_event() -> None:
    class StartSignalingTTS(FakeTTS):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()

        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            self.started.set()
            async for event in super().synthesize(payload):
                yield event

    tts = StartSignalingTTS()
    provider_started_before_done = False

    class OrderingAgent(ReplyAgent):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            nonlocal provider_started_before_done
            _ = turn_input, recorder, cancel_token
            yield AgentBridgeEvent(kind="text_delta", text="Reply.")
            provider_started_before_done = tts.started.is_set()
            yield AgentBridgeEvent(kind="done", text="Reply.")

    session = Session(_config(tts=tts, agent=OrderingAgent()))
    session._turn = TurnContext("turn-prioritize-tts", CancelToken())

    await session._spoken_reply.run("hello", token=None)

    assert provider_started_before_done is True


@pytest.mark.asyncio
async def test_agent_delta_handler_failure_rejects_speculative_tts() -> None:
    class StartSignalingTTS(FakeTTS):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()

        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            self.started.set()
            async for event in super().synthesize(payload):
                yield event

    tts = StartSignalingTTS()
    event_bus = EventBus(handler_error_policy="raise")
    bot_started: list[BotStartedSpeaking] = []
    audio: list[TTSAudio] = []
    errors: list[Error] = []
    session = Session(_config(tts=tts, event_bus=event_bus))

    async def _fail_delta_handler(_event: AgentDelta) -> None:
        raise RuntimeError("delta handler failed")

    event_bus.subscribe(AgentDelta, _fail_delta_handler)
    event_bus.subscribe(BotStartedSpeaking, bot_started.append)
    event_bus.subscribe(TTSAudio, audio.append)
    event_bus.subscribe(Error, errors.append)
    session._turn = TurnContext("turn-reject-delta", CancelToken())

    await asyncio.wait_for(session._spoken_reply.run("hello", token=None), timeout=0.5)

    assert tts.started.is_set()
    assert bot_started == []
    assert audio == []
    assert any(event.stage == ErrorStage.AGENT for event in errors)


@pytest.mark.asyncio
async def test_first_tts_lifecycle_wait_is_outside_agent_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    lifecycle_started = asyncio.Event()
    release_lifecycle = asyncio.Event()
    agent_wait_finished = asyncio.Event()
    session = Session(_config(timeout_config=TimeoutConfig(agent_timeout=0.01)))

    async def _block_lifecycle(_event: BotStartedSpeaking) -> None:
        lifecycle_started.set()
        await release_lifecycle.wait()

    async def _observe_agent_wait(task: asyncio.Task[None], **_kwargs: object) -> None:
        await task
        agent_wait_finished.set()

    session.event_bus.subscribe(BotStartedSpeaking, _block_lifecycle)
    monkeypatch.setattr("easycat.session._spoken_reply.with_agent_timeout", _observe_agent_wait)
    session._turn = TurnContext("turn-lifecycle-timeout", CancelToken())

    run_task = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    try:
        await asyncio.wait_for(lifecycle_started.wait(), timeout=0.5)
        await asyncio.wait_for(agent_wait_finished.wait(), timeout=0.5)
        assert not run_task.done()
    finally:
        release_lifecycle.set()

    await asyncio.wait_for(run_task, timeout=0.5)


async def test_first_synthesis_is_cancelled_and_drained_with_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_started = asyncio.Event()
    provider_finalized = asyncio.Event()
    never_release = asyncio.Event()
    provider_tasks: list[asyncio.Task[TTSSynthResult]] = []
    session = Session(_config())
    turn = TurnContext("turn-owned-first-synthesis", CancelToken())
    session._turn = turn
    state = _Reply(
        turn=turn,
        identity=session._turn_lifecycle.capture_identity(),
        activity=session._turn_manager.capture_activity(),
        token=turn.cancel_token,
        queue=asyncio.Queue(),
    )
    state.queue.put_nowait(TTSInput("Reply."))

    async def _begin_synthesis(
        _payload: TTSInput,
        _token: CancelToken | None,
        *,
        is_active: object,
        lifecycle_ready: asyncio.Future[bool] | None = None,
        activity_started: object = None,
        progress: TTSSynthResult | None = None,
    ) -> asyncio.Task[TTSSynthResult]:
        _ = is_active, lifecycle_ready, activity_started, progress

        async def _blocked_provider() -> TTSSynthResult:
            provider_started.set()
            try:
                await never_release.wait()
                return TTSSynthResult()
            finally:
                provider_finalized.set()

        task = asyncio.create_task(_blocked_provider())
        provider_tasks.append(task)
        return task

    monkeypatch.setattr(
        session._tts_scheduler,
        "begin_synthesis_with_bot_start",
        _begin_synthesis,
    )

    consumer = asyncio.create_task(session._spoken_reply._synthesize_queued_payloads(state))
    await asyncio.wait_for(provider_started.wait(), timeout=0.5)
    consumer.cancel()

    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert provider_finalized.is_set()
    assert len(provider_tasks) == 1
    assert provider_tasks[0].cancelled()


@pytest.mark.asyncio
async def test_run_streaming_agent_emits_bot_stopped_after_drain() -> None:
    """``bot_stopped_speaking`` must be emitted after drain when not stopping."""
    stopped: list[BotStoppedSpeaking] = []
    order: list[str] = []
    session = Session(_config())
    session.event_bus.subscribe(AgentFinal, lambda _e: order.append("agent_final"))

    def _record_stopped(event: BotStoppedSpeaking) -> None:
        stopped.append(event)
        order.append("bot_stopped")

    session.event_bus.subscribe(BotStoppedSpeaking, _record_stopped)
    session._begin_turn("turn-stop2", CancelToken())
    await session._spoken_reply.run("hello", token=None)
    assert len(stopped) == 1
    assert order == ["agent_final", "bot_stopped"]


async def test_agent_phase_failure_releases_tts_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session(_config())
    turn = TurnContext("turn-agent-phase-failure", CancelToken())
    session._turn = turn
    captured_tts_task: asyncio.Task[None] | None = None

    async def _fail_lifecycle_wait(
        _state: _Reply,
        tts_task: asyncio.Task[None],
    ) -> None:
        nonlocal captured_tts_task
        captured_tts_task = tts_task
        await asyncio.sleep(0)
        raise RuntimeError("lifecycle wait failed")

    monkeypatch.setattr(
        session._spoken_reply,
        "_await_first_tts_lifecycle_ready",
        _fail_lifecycle_wait,
    )

    with pytest.raises(RuntimeError, match="lifecycle wait failed"):
        await session._spoken_reply.run("hello", token=None, turn=turn)

    assert captured_tts_task is not None
    await asyncio.wait_for(
        asyncio.gather(captured_tts_task, return_exceptions=True),
        timeout=0.5,
    )
    assert captured_tts_task.done()


async def test_agent_final_cancellation_drains_tts_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    final_handler_started = asyncio.Event()
    tts_consumer_started = asyncio.Event()
    tts_consumer_finalized = asyncio.Event()
    never_release = asyncio.Event()
    session = Session(_config())
    turn = TurnContext("turn-agent-final-cancel", CancelToken())
    session._turn = turn

    async def _blocked_tts_consumer(state: _Reply) -> None:
        tts_consumer_started.set()
        state.first_tts_lifecycle_ready.set()
        try:
            await never_release.wait()
        finally:
            tts_consumer_finalized.set()

    async def _blocked_final_handler(_event: AgentFinal) -> None:
        final_handler_started.set()
        await never_release.wait()

    monkeypatch.setattr(
        session._spoken_reply,
        "_consume_tts_payloads",
        _blocked_tts_consumer,
    )
    session.event_bus.subscribe(AgentFinal, _blocked_final_handler)

    run_task = asyncio.create_task(session._spoken_reply.run("hello", token=None, turn=turn))
    await asyncio.wait_for(tts_consumer_started.wait(), timeout=0.5)
    await asyncio.wait_for(final_handler_started.wait(), timeout=0.5)
    run_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run_task

    assert tts_consumer_finalized.is_set()


@pytest.mark.asyncio
async def test_run_streaming_agent_records_total_latency_metric() -> None:
    journal = InMemoryRingBuffer(capacity=64)
    session = Session(
        _config(
            journal=journal,
        )
    )
    turn = TurnContext("turn-total-latency", CancelToken())
    turn.end_time = time.monotonic() - 1.0
    session._turn = turn

    await session._spoken_reply.run("hello", token=None, turn=turn)

    metric = next(record for record in journal.read() if record.name == "turn_total_latency_ms")
    assert metric.kind == JournalRecordKind.METRIC
    assert metric.turn_id == turn.id
    assert metric.data["from"] == "turn_ended"
    assert metric.data["to"] == "first_tts_audio"
    assert isinstance(metric.data["value"], float)
    # Latency is reported, not gated: no budget tags or alert records.
    assert "latency_budget_exceeded" not in metric.data
    assert not any(record.name == "latency_budget_exceeded" for record in journal.read())


@pytest.mark.asyncio
async def test_suppressed_playback_keeps_draining_a_streaming_producer() -> None:
    """``cancel_tts_playback`` lets the agent write on, and its text is still read.

    With nobody reading the queue of 64 payloads, the agent blocks on it and the
    turn ends in a spurious ``AgentTimeoutError``.
    """
    suppressed = asyncio.Event()

    class _LongStreamingAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            # Well past the 64-slot payload queue, all produced *after*
            # playback was suppressed.
            await suppressed.wait()
            for index in range(200):
                yield AgentBridgeEvent(kind="text_delta", text=f"Sentence {index}. ")
            yield AgentBridgeEvent(kind="done", text="")

    session = Session(
        _config(
            agent=AgentRunner(_LongStreamingAgent()),
            timeout_config=TimeoutConfig(agent_timeout=5.0),
        )
    )
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    session._turn = TurnContext("turn-suppressed", CancelToken())
    turn_task = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    await asyncio.sleep(0)

    await session.cancel_tts_playback()
    assert session._tts_scheduler.is_playback_suppressed is True
    suppressed.set()

    # The turn settles on the producer's own sentinel, well inside the timeout.
    await asyncio.wait_for(turn_task, timeout=10)

    assert not [e for e in errors if isinstance(e.exception, AgentTimeoutError)], (
        "a suppressed-playback turn must not time out the agent"
    )
    # Nothing was synthesized while suppressed...
    assert session._config.tts.synthesized_texts == []
    # ...but the discarded payloads are still recorded for interruption
    # estimation, exactly as the single-payload break path used to record one.
    assert session._turn_manager.state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_agent_timeout_delivers_the_stop_sentinel_on_a_full_queue() -> None:
    """An agent timeout ends the turn while the payload queue is full.

    The consumer still runs then, so it must get the stop sentinel. Without it
    the turn stays in BOT_SPEAKING on a quiet line.
    """

    class _VerboseSlowAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            # More sentences than the queue holds, so the producer ends up
            # backpressured on a full queue when the timeout fires.
            for index in range(200):
                yield AgentBridgeEvent(kind="text_delta", text=f"Sentence {index}. ")
            await asyncio.sleep(10)
            yield AgentBridgeEvent(kind="done", text="")

    class _SlowTTS(FakeTTS):
        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            # TTS is slower than the LLM, so the queue stays full.
            await asyncio.sleep(0.02)
            self.synthesized_texts.append(payload.text)
            yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())

    session = Session(
        _config(
            agent=AgentRunner(_VerboseSlowAgent()),
            tts=_SlowTTS(),
            timeout_config=TimeoutConfig(agent_timeout=0.15),
        )
    )
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    session._turn = TurnContext("turn-sentinel", CancelToken())
    await asyncio.wait_for(
        session._spoken_reply.run("hello", token=None),
        timeout=20,
    )

    assert any(e.stage == ErrorStage.AGENT for e in errors)
    assert session._turn_manager.state == TurnManagerState.IDLE


class _TalkativeAgent(_TestBridgeBase):
    """Yields more sentences than the TTS queue holds."""

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        for index in range(200):
            yield AgentBridgeEvent(kind="text_delta", text=f"Sentence {index}. ")
            if index == 0:
                await asyncio.sleep(0.05)
        yield AgentBridgeEvent(kind="done", text="")


async def test_agent_timeout_after_the_runner_timeout_still_ends_the_turn() -> None:
    """The runner's own timeout and ``agent_timeout`` are equal by default.

    When the runner's fires first, the producer reports the error and waits for
    room to send the stop sentinel. ``agent_timeout`` then cancels that wait.
    """
    errors: list[Error] = []

    class _SlowTTS(FakeTTS):
        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            if len(errors) < 2:
                await asyncio.sleep(0.05)
            yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())

    session = Session(
        _config(
            agent=AgentRunner(_TalkativeAgent(), AgentRunnerConfig(timeout=0.14)),
            tts=_SlowTTS(),
            timeout_config=TimeoutConfig(agent_timeout=0.18),
        )
    )
    session.event_bus.subscribe(Error, lambda e: errors.append(e))
    session._turn = TurnContext("turn-two-timeouts", CancelToken())

    await asyncio.wait_for(
        session._spoken_reply.run("hello", token=None),
        timeout=10,
    )

    assert errors and all(e.stage == ErrorStage.AGENT for e in errors)
    assert session._turn_manager.state == TurnManagerState.IDLE


async def test_long_reply_after_a_tts_failure_still_ends_the_turn() -> None:
    """The consumer keeps reading after TTS fails, so the agent can finish."""

    class _BrokenTTS(FakeTTS):
        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            raise RuntimeError("tts down")
            yield

    session = Session(
        _config(
            agent=AgentRunner(_TalkativeAgent()),
            tts=_BrokenTTS(),
            timeout_config=TimeoutConfig(agent_timeout=60.0),
        )
    )
    errors: list[Error] = []
    finals: list[AgentFinal] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))
    session.event_bus.subscribe(AgentFinal, lambda e: finals.append(e))
    session._turn = TurnContext("turn-tts-down", CancelToken())

    await asyncio.wait_for(
        session._spoken_reply.run("hello", token=None),
        timeout=10,
    )

    assert [e.stage for e in errors] == [ErrorStage.TTS]
    assert len(finals) == 1 and "Sentence 199." in finals[0].text
    assert session._turn_manager.state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_agent_timeout_emits_error() -> None:
    """Hitting the agent timeout emits an Error event."""

    class _SlowAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            await asyncio.sleep(0.5)
            yield AgentBridgeEvent(kind="done", text="")

    session = Session(
        _config(
            agent=AgentRunner(_SlowAgent()),
            timeout_config=TimeoutConfig(agent_timeout=0.05),
        )
    )
    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    session._turn = TurnContext("turn-timeout", CancelToken())
    await session._spoken_reply.run("hello", token=None)
    assert any(e.stage == ErrorStage.AGENT for e in errors)


def test_negative_interruption_settings_count_as_zero() -> None:
    session = Session(
        _config(
            interruption_latency_compensation_ms=-500,
            interruption_ack_stale_ms=-500,
            interruption_ack_tail_cap_ms=-500,
        )
    )
    assert session._spoken_reply._interruption_latency_ms == 0
    assert session._spoken_reply._interruption_ack_stale_ms == 0
    assert session._spoken_reply._interruption_ack_tail_cap_ms == 0
