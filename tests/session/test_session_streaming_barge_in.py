"""What a barge-in does to a reply that is still being written or spoken."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import Mock

import pytest

from easycat.agents.runner import AgentRunner
from easycat.cancel import CancelToken
from easycat.events import (
    AgentDelta,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    ToolCallResult,
    ToolCallStarted,
    TTSEvent,
    TTSEventType,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session.interruption import TtsChunk
from easycat.tts.input import TTSInput
from tests._fakes import FakeTransport, FakeTTS
from tests.session._session_streaming_helpers import (
    FastDoneAgent,
    ScriptedAgent,
    SlowStartTTS,
    SlowStreamingAgent,
    SlowToolCallingAgent,
    _chunk,
    make_voice_session,
    text_reply,
)


def _session_with_a_caller(agent: Any, **parts: Any) -> Session:
    """A session whose caller says one thing."""
    return make_voice_session(agent, transport=FakeTransport([_chunk(), _chunk()]), **parts)


def _arm(session: Session, event_type: type) -> asyncio.Event:
    """Return an event that is set at the first ``event_type``. Call it before ``start()``."""
    seen = asyncio.Event()
    session.on(event_type, lambda _event: seen.set())
    return seen


async def _cancel_token_after(session: Session, seen: asyncio.Event) -> CancelToken:
    """Wait for ``seen`` and return the token of the turn that is running then."""
    await asyncio.wait_for(seen.wait(), timeout=1.0)
    assert session._turn is not None
    return session._turn.cancel_token


# ── While the agent is writing ───────────────────────────────────


async def test_a_barge_in_stops_the_agent_after_a_word_or_two() -> None:
    agent = SlowStreamingAgent()
    session = _session_with_a_caller(agent)
    deltas: list[AgentDelta] = []
    session.on(AgentDelta, deltas.append)
    first_delta = _arm(session, AgentDelta)

    async with session:
        token = await _cancel_token_after(session, first_delta)
        token.cancel()
        await asyncio.wait_for(agent.cancel_observed.wait(), timeout=1.0)

    assert 1 <= len(deltas) <= 2


async def test_a_running_tool_call_may_finish() -> None:
    session = _session_with_a_caller(SlowToolCallingAgent())
    started: list[ToolCallStarted] = []
    results: list[ToolCallResult] = []
    session.on(ToolCallStarted, started.append)
    session.on(ToolCallResult, results.append)
    tool_started = _arm(session, ToolCallStarted)
    tool_finished = _arm(session, ToolCallResult)

    async with session:
        token = await _cancel_token_after(session, tool_started)
        token.cancel()
        await asyncio.wait_for(tool_finished.wait(), timeout=1.0)

    assert [event.tool_name for event in started] == ["database_update"]
    assert [event.result for event in results] == ["row updated"]


@pytest.mark.parametrize("mode", ["truncate", "message"])
async def test_the_agent_is_told_what_was_heard(mode: str) -> None:
    """Nothing here: its first words wait for the end of a sentence that never comes."""
    agent = SlowToolCallingAgent()
    session = _session_with_a_caller(agent, interruption_mode=mode)
    first_delta = _arm(session, AgentDelta)

    async with session:
        token = await _cancel_token_after(session, first_delta)
        token.cancel()
        await asyncio.wait_for(agent.interruption_observed.wait(), timeout=1.0)

    assert agent.interruption_notified
    assert agent.interruption_text_spoken == ""
    assert agent.interruption_mode == mode


async def test_a_runner_notes_the_interruption_once() -> None:
    agent = SlowToolCallingAgent()
    runner = AgentRunner(agent)
    session = _session_with_a_caller(runner, interruption_mode="message")
    first_delta = _arm(session, AgentDelta)

    async with session:
        token = await _cancel_token_after(session, first_delta)
        token.cancel()
        await asyncio.wait_for(agent.interruption_observed.wait(), timeout=1.0)

    notes = [
        entry
        for entry in runner.history
        if entry["role"] == "system" and "interrupted" in entry["content"].lower()
    ]
    assert len(notes) == 1


# ── While the reply is spoken, after the agent has finished ──────


async def _reply_and_cancel_before_audio(
    session: Session, agent: FastDoneAgent, tts: SlowStartTTS, turn: TurnContext
) -> None:
    session._turn = turn
    reply = asyncio.create_task(session._spoken_reply.run("test", token=turn.cancel_token))
    await agent.finished.wait()
    await tts.started.wait()
    turn.cancel_token.cancel()
    await reply


async def test_a_cancel_during_playback_corrects_the_agent_history() -> None:
    agent, tts = FastDoneAgent(), SlowStartTTS()
    session = make_voice_session(agent, tts=tts)

    await _reply_and_cancel_before_audio(
        session, agent, tts, TurnContext("test-turn", CancelToken())
    )

    assert agent.interruption_notified
    assert agent.interruption_text_spoken == ""
    assert agent.interruption_mode == "truncate"


async def test_a_cancel_between_two_chunks_corrects_the_agent_history() -> None:
    class SlowTTS(FakeTTS):
        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            for _ in range(5):
                await asyncio.sleep(0.1)
                yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())

    agent = ScriptedAgent(*text_reply("Hello world."))
    session = _session_with_a_caller(agent, tts=SlowTTS())
    playback_started = _arm(session, BotStartedSpeaking)

    async with session:
        token = await _cancel_token_after(session, playback_started)
        token.cancel()
        await asyncio.wait_for(agent.interruption_observed.wait(), timeout=1.0)

    assert agent.interruption_notified
    assert agent.interruption_mode == "truncate"


async def test_cancelling_the_task_of_the_reply_corrects_the_agent_history() -> None:
    agent, tts = FastDoneAgent(), SlowStartTTS()
    session = make_voice_session(agent, tts=tts)
    turn = TurnContext("turn-cancelled-streaming", CancelToken())
    session._turn = turn

    reply = asyncio.create_task(session._spoken_reply.run("test", token=turn.cancel_token))
    try:
        await agent.finished.wait()
        await tts.started.wait()
        turn.record_barge_in()
        reply.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reply
    finally:
        await session.stop()

    assert agent.interruption_notified
    assert agent.interruption_text_spoken == ""
    assert agent.interruption_mode == "truncate"


@pytest.mark.parametrize("notified", [True, False])
async def test_the_journal_says_whether_the_agent_took_the_correction(
    notified: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, tts = FastDoneAgent(), SlowStartTTS()
    journal = InMemoryRingBuffer()
    session = make_voice_session(agent, tts=tts, journal=journal)
    if not notified:
        failing_bridge = Mock(side_effect=RuntimeError("history is read-only"))
        monkeypatch.setattr(agent, "apply_interruption", failing_bridge)

    await _reply_and_cancel_before_audio(
        session, agent, tts, TurnContext("turn-interruption-journal", CancelToken())
    )

    [record] = [
        record for record in journal.read() if record.name == "assistant_interruption_notified"
    ]
    assert record.turn_id == "turn-interruption-journal"
    assert record.data == {
        "source": "streaming_turn",
        "mode": "truncate",
        "text_spoken": "",
        "notified": notified,
    }


async def test_the_cutoff_is_the_time_of_the_cancel_not_of_an_earlier_barge_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutoffs: list[float | None] = []

    def capture_cutoff(
        send_log: object, playback_ack_log: object, cutoff_time: float | None, **_: object
    ) -> int:
        cutoffs.append(cutoff_time)
        return 0

    monkeypatch.setattr(
        "easycat.session.interruption._audio_bytes_likely_heard_hybrid", capture_cutoff
    )
    agent, tts = FastDoneAgent(), SlowStartTTS()
    turn = TurnContext("test-turn", CancelToken())
    turn.last_barge_in_time = 20.0

    await _reply_and_cancel_before_audio(make_voice_session(agent, tts=tts), agent, tts, turn)

    assert turn.cancel_token.cancelled_at is not None
    assert cutoffs[-1] == pytest.approx(turn.cancel_token.cancelled_at)


# ── Text that waits for the TTS was not heard ────────────────────


@pytest.mark.parametrize(
    ("deltas", "pause_before_cancel"),
    [
        pytest.param(["First sentence. ", "Second sentence."], 0.2, id="taken-from-the-queue"),
        pytest.param(
            ["First sentence. Second sentence. ", "Third sentence."], 0, id="still-in-the-queue"
        ),
    ],
)
async def test_text_that_was_never_synthesized_counts_as_not_heard(
    deltas: list[str], pause_before_cancel: float
) -> None:
    token = CancelToken()

    class CancelAfterFirstChunkTTS(FakeTTS):
        calls = 0

        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            self.calls += 1
            assert self.calls == 1, "nothing is synthesized after the cancel"
            yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())
            await asyncio.sleep(pause_before_cancel)
            token.cancel()

    agent = ScriptedAgent(*text_reply(*deltas))
    tts = CancelAfterFirstChunkTTS()
    session = make_voice_session(agent, tts=tts)

    async with session:
        session._turn = TurnContext("test-turn", token)
        await session._spoken_reply.run("hello", token=token)

    assert tts.calls == 1
    assert agent.interruption_notified


async def test_text_left_in_the_queue_is_counted_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = CancelToken()
    counted: list[TtsChunk] = []

    class ExplodingTTS(FakeTTS):
        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            token.cancel()
            raise RuntimeError("boom")
            yield

    def capture_chunks(chunks: list[TtsChunk], audio_bytes_sent: int, **_: object) -> str:
        assert audio_bytes_sent == 1
        counted.extend(chunks)
        return ""

    monkeypatch.setattr(
        "easycat.session.interruption._audio_bytes_likely_heard_hybrid", lambda *_, **__: 1
    )
    monkeypatch.setattr("easycat.session.interruption._estimate_text_spoken", capture_chunks)
    agent = ScriptedAgent(*text_reply("First sentence. ", "Second sentence."))
    session = make_voice_session(agent, tts=ExplodingTTS())

    async with session:
        session._turn = TurnContext("test-turn", token)
        await session._spoken_reply.run("hello", token=token)

    assert counted
    assert all(isinstance(chunk.text, str) for chunk in counted)


# ── After the reply was heard in full ────────────────────────────


@pytest.mark.parametrize(
    "deltas", [["Hello world."], ["First sentence. ", "Second sentence."]], ids=["one", "two"]
)
async def test_a_cancel_after_the_last_word_changes_nothing(deltas: list[str]) -> None:
    agent = ScriptedAgent(*text_reply(*deltas))
    runner = AgentRunner(agent)
    tts = FakeTTS()
    session = _session_with_a_caller(runner, tts=tts)
    first_delta = _arm(session, AgentDelta)
    playback_finished = _arm(session, BotStoppedSpeaking)

    async with session:
        token = await _cancel_token_after(session, first_delta)
        await asyncio.wait_for(playback_finished.wait(), timeout=5.0)
        token.cancel()
        await asyncio.sleep(0.1)

    assert tts.synthesized_texts == deltas
    assert not agent.interruption_notified
    assert runner.history[-1] == {"role": "assistant", "content": "".join(deltas)}
