"""A turn whose agent or TTS fails or takes too long, and the turn after it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.cancel import CancelToken
from easycat.events import (
    AgentFinal,
    BotStoppedSpeaking,
    Error,
    ErrorStage,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManagerState
from easycat.timeouts import AgentTimeoutError, TimeoutConfig, TTSTimeoutError
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeTransport, FakeTTS
from tests.session._session_streaming_helpers import (
    FailingStreamingAgent,
    FastDoneAgent,
    HeldOpenTransport,
    TimeoutThenRecoverStreamingAgent,
    TimeoutThenRecoverTTS,
    _chunk,
    make_voice_session,
)


async def test_session_basic_agent_error_emits_event():
    """Agent exceptions should emit Error events and not crash the session."""

    class BrokenAgent:
        async def run(self, text: str) -> str:
            raise ValueError("oops")

    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    session = make_voice_session(BrokenAgent(), transport=transport)

    errors: list[Error] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))

    await session.start()
    await asyncio.sleep(0.2)
    await session.stop()

    assert len(errors) >= 1
    assert errors[0].stage == ErrorStage.AGENT
    assert isinstance(errors[0].exception, ValueError)


async def test_agent_failure_fallback_uses_normal_tts_and_journals():
    seen_errors: list[Exception] = []
    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    tts = FakeTTS()
    journal = InMemoryRingBuffer(capacity=1000)
    session = make_voice_session(
        FailingStreamingAgent(),
        transport=transport,
        tts=tts,
        journal=journal,
        on_agent_failure=lambda error: (
            seen_errors.append(error) or "I am having trouble. Please try again."
        ),
    )
    bot_stopped = asyncio.Event()
    session.event_bus.subscribe(BotStoppedSpeaking, lambda _event: bot_stopped.set())

    await session.start()
    await asyncio.wait_for(bot_stopped.wait(), timeout=1.0)
    await session.stop()

    assert len(seen_errors) == 1
    assert isinstance(seen_errors[0], RuntimeError)
    assert tts.synthesized_texts == ["I am having trouble. Please try again."]
    assert transport.sent
    [record] = [item for item in journal.read() if item.name == "agent_failure_fallback"]
    assert record.data == {
        "text": "I am having trouble. Please try again.",
        "error_type": "RuntimeError",
    }
    assert record.turn_id is not None


async def test_agent_timeout_uses_spoken_failure_fallback():
    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    tts = FakeTTS()
    session = make_voice_session(
        TimeoutThenRecoverStreamingAgent(),
        transport=transport,
        tts=tts,
        timeout_config=TimeoutConfig(agent_timeout=0.01),
        on_agent_failure="The service is taking too long. Please try again.",
    )
    errors: list[Error] = []
    bot_stopped = asyncio.Event()
    session.event_bus.subscribe(Error, lambda event: errors.append(event))
    session.event_bus.subscribe(BotStoppedSpeaking, lambda _event: bot_stopped.set())

    await session.start()
    await asyncio.wait_for(bot_stopped.wait(), timeout=1.0)
    await session.stop()

    assert any(isinstance(event.exception, AgentTimeoutError) for event in errors)
    assert tts.synthesized_texts == ["The service is taking too long. Please try again."]
    assert transport.sent


async def test_agent_timeout_drops_unfinished_fragment_before_fallback():
    class PartialTimeoutAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            yield AgentBridgeEvent(kind="text_delta", text="unfinished fragment")
            await asyncio.Event().wait()

    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    tts = FakeTTS()
    session = make_voice_session(
        PartialTimeoutAgent(),
        transport=transport,
        tts=tts,
        timeout_config=TimeoutConfig(agent_timeout=0.01),
        on_agent_failure="Please try again.",
    )
    bot_stopped = asyncio.Event()
    session.event_bus.subscribe(BotStoppedSpeaking, lambda _event: bot_stopped.set())

    await session.start()
    await asyncio.wait_for(bot_stopped.wait(), timeout=1.0)
    await session.stop()

    assert tts.synthesized_texts == ["Please try again."]


async def test_agent_failure_fallback_is_skipped_after_response_audio():
    class PartialResponseAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            yield AgentBridgeEvent(kind="text_delta", text="Partial answer.")
            await asyncio.sleep(0.02)
            raise RuntimeError("agent failed after playback began")

    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    tts = FakeTTS()
    journal = InMemoryRingBuffer(capacity=1000)
    session = make_voice_session(
        PartialResponseAgent(),
        transport=transport,
        tts=tts,
        journal=journal,
        on_agent_failure="Please try again.",
    )
    bot_stopped = asyncio.Event()
    session.event_bus.subscribe(BotStoppedSpeaking, lambda _event: bot_stopped.set())

    await session.start()
    await asyncio.wait_for(bot_stopped.wait(), timeout=1.0)
    await session.stop()

    assert tts.synthesized_texts == ["Partial answer."]
    assert transport.sent
    assert all(record.name != "agent_failure_fallback" for record in journal.read())


async def test_streaming_agent_timeout_does_not_poison_next_turn() -> None:
    """A timed-out streaming turn should not prevent the next turn from succeeding."""

    agent = TimeoutThenRecoverStreamingAgent()
    tts = FakeTTS()
    session = make_voice_session(agent, tts=tts, timeout_config=TimeoutConfig(agent_timeout=0.03))

    errors: list[Error] = []
    finals: list[AgentFinal] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))
    session.event_bus.subscribe(AgentFinal, lambda e: finals.append(e))

    session._turn = TurnContext("turn-1", CancelToken())
    await session._spoken_reply.run("first", token=None)
    session._turn = TurnContext("turn-2", CancelToken())
    await session._spoken_reply.run("second", token=None)

    assert len(errors) == 1
    assert errors[0].stage == ErrorStage.AGENT
    assert isinstance(errors[0].exception, AgentTimeoutError)
    assert len(finals) == 1
    assert finals[0].text == "Recovered."
    assert tts.synthesized_texts == ["Recovered."]


async def test_streaming_agent_timeout_cancels_before_error_dispatch() -> None:
    """Late agent success must not overtake a slow timeout error handler."""

    class LateSuccessAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            await asyncio.sleep(0.02)
            yield AgentBridgeEvent(kind="text_delta", text="Late success.")
            yield AgentBridgeEvent(kind="done", text="Late success.")

    tts = FakeTTS()
    session = make_voice_session(
        LateSuccessAgent(), tts=tts, timeout_config=TimeoutConfig(agent_timeout=0.01)
    )

    errors: list[Error] = []
    finals: list[AgentFinal] = []

    async def record_error_slowly(event: Error) -> None:
        await asyncio.sleep(0.03)
        errors.append(event)

    session.event_bus.subscribe(Error, record_error_slowly)
    session.event_bus.subscribe(AgentFinal, lambda event: finals.append(event))
    session._turn = TurnContext("turn-1", CancelToken())

    await session._spoken_reply.run("first", token=None)

    assert len(errors) == 1
    assert isinstance(errors[0].exception, AgentTimeoutError)
    assert finals == []
    assert tts.synthesized_texts == []


async def test_streaming_agent_timeout_drains_cleanup_before_error_dispatch() -> None:
    cleanup_finished = asyncio.Event()

    class SlowCleanupAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            try:
                await asyncio.Event().wait()
                yield AgentBridgeEvent(kind="done", text="unreachable")
            finally:
                await asyncio.sleep(0.02)
                cleanup_finished.set()

    session = make_voice_session(
        SlowCleanupAgent(), timeout_config=TimeoutConfig(agent_timeout=0.01)
    )
    cleanup_seen_by_handler: list[bool] = []

    def record_error(event: Error) -> None:
        _ = event
        cleanup_seen_by_handler.append(cleanup_finished.is_set())

    session.event_bus.subscribe(Error, record_error)
    session._turn = TurnContext("turn-1", CancelToken())

    await session._spoken_reply.run("first", token=None)

    assert cleanup_seen_by_handler == [True]


async def test_streaming_tts_timeout_does_not_poison_next_turn() -> None:
    """A first-byte TTS timeout should still allow a later turn to synthesize."""

    tts = TimeoutThenRecoverTTS()
    session = make_voice_session(
        FastDoneAgent(), tts=tts, timeout_config=TimeoutConfig(tts_first_byte_timeout=0.01)
    )

    errors: list[Error] = []
    finals: list[AgentFinal] = []
    session.event_bus.subscribe(Error, lambda e: errors.append(e))
    session.event_bus.subscribe(AgentFinal, lambda e: finals.append(e))

    session._turn = TurnContext("turn-1", CancelToken())
    await session._spoken_reply.run("first", token=None)
    assert tts.cancels == 1, "else the provider goes on with the sentence"
    session._turn = TurnContext("turn-2", CancelToken())
    await session._spoken_reply.run("second", token=None)

    assert len(errors) == 1
    assert errors[0].stage == ErrorStage.TTS
    assert isinstance(errors[0].exception, TTSTimeoutError)
    assert [event.text for event in finals] == ["Quick reply.", "Quick reply."]
    assert tts.synthesized_texts == ["Quick reply.", "Quick reply."]


async def test_voice_turn_tts_timeout_settles_published_turn_task() -> None:
    """The timeout is handled in a child of the turn's task, which must not wait for that."""
    tts = TimeoutThenRecoverTTS()
    session = make_voice_session(
        FastDoneAgent(),
        transport=HeldOpenTransport(chunks=[_chunk(), _chunk()]),
        tts=tts,
        timeout_config=TimeoutConfig(tts_first_byte_timeout=0.01),
    )
    errors: list[Error] = []
    finals: list[AgentFinal] = []
    stopped_speaking: list[BotStoppedSpeaking] = []
    timed_out = asyncio.Event()

    def _record_error(event: Error) -> None:
        errors.append(event)
        timed_out.set()

    session.event_bus.subscribe(Error, _record_error)
    session.event_bus.subscribe(AgentFinal, finals.append)
    session.event_bus.subscribe(BotStoppedSpeaking, stopped_speaking.append)

    await session.start()
    try:
        await asyncio.wait_for(timed_out.wait(), timeout=2.0)
        turn_task = session._tts_scheduler.active_turn_task
        assert turn_task is not None
        done, _ = await asyncio.wait({turn_task}, timeout=2.0)
        assert turn_task in done, "on_turn_ended task never settled after the TTS timeout"
        assert not turn_task.cancelled()
        assert turn_task.exception() is None
        assert session._turn_manager.state is TurnManagerState.IDLE
    finally:
        await asyncio.wait_for(session.stop(force=True), timeout=2.0)

    assert len(errors) == 1
    assert errors[0].stage == ErrorStage.TTS
    assert isinstance(errors[0].exception, TTSTimeoutError)
    assert [event.text for event in finals] == ["Quick reply."]
    assert len(stopped_speaking) == 1
    assert tts.synthesized_texts == ["Quick reply."]


async def test_voice_turn_tts_timeout_then_graceful_stop_completes() -> None:
    """After a TTS timeout settles, a graceful ``stop()`` closes the session."""
    session = make_voice_session(
        FastDoneAgent(),
        transport=HeldOpenTransport(chunks=[_chunk(), _chunk()]),
        tts=TimeoutThenRecoverTTS(),
        timeout_config=TimeoutConfig(tts_first_byte_timeout=0.01),
    )
    stopped_speaking = asyncio.Event()
    session.event_bus.subscribe(BotStoppedSpeaking, lambda _e: stopped_speaking.set())

    await session.start()
    try:
        await asyncio.wait_for(stopped_speaking.wait(), timeout=2.0)
        await asyncio.wait_for(session.stop(), timeout=2.0)
    finally:
        await asyncio.wait_for(session.stop(force=True), timeout=2.0)

    assert not session.is_running
