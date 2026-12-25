"""A reply on its way from the agent to the TTS and the events."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.agents.runner import AgentRunner
from easycat.cancel import CancelToken
from easycat.events import (
    AgentDelta,
    AgentFinal,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Event,
    STTFinal,
    ToolCallDelta,
    ToolCallResult,
    ToolCallStarted,
    TTSAudio,
    TTSEvent,
    TTSEventType,
)
from easycat.session._turn_context import TurnContext
from easycat.tts.input import TTSInput
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeTransport, FakeTTS
from tests.session._session_streaming_helpers import (
    ScriptedAgent,
    SlowStreamingAgent,
    _chunk,
    make_voice_session,
    text_reply,
)


async def _talk_to(agent: Any) -> tuple[list[Event], list[str]]:
    """Say "hello" to ``agent``. Returns the events of the turn and what was spoken."""
    tts = FakeTTS()
    transport = FakeTransport(chunks=[_chunk(), _chunk()])
    session = make_voice_session(agent, transport=transport, tts=tts)
    events: list[Event] = []
    finished = asyncio.Event()
    session.on(Event, events.append)
    session.on(BotStoppedSpeaking, lambda _event: finished.set())
    async with session:
        await asyncio.wait_for(finished.wait(), timeout=1.0)
    return events, tts.synthesized_texts


def _texts(events: list[Event], event_type: type[AgentDelta | AgentFinal]) -> list[str]:
    return [event.text for event in events if isinstance(event, event_type)]


async def test_an_agent_with_only_run_answers() -> None:
    class PlainAgent:
        async def run(self, text: str) -> str:
            return text.upper()

    events, spoken = await _talk_to(PlainAgent())

    assert {AgentDelta, BotStartedSpeaking, BotStoppedSpeaking} <= {type(e) for e in events}
    assert _texts(events, AgentFinal) == ["HELLO"]
    assert spoken == ["HELLO"]


async def test_a_runner_streams_and_remembers_the_turn() -> None:
    runner = AgentRunner(ScriptedAgent(*text_reply("Reply: hello")))

    events, _spoken = await _talk_to(runner)

    assert {
        STTFinal,
        AgentDelta,
        AgentFinal,
        BotStartedSpeaking,
        TTSAudio,
        BotStoppedSpeaking,
    } <= {type(event) for event in events}
    assert len(runner.history) == 2
    assert runner.history[0]["content"] == "hello"


async def test_each_delta_is_an_event_and_each_sentence_is_spoken_by_itself() -> None:
    deltas = ["Hello ", "world. ", "How are you? ", "I am fine."]

    events, spoken = await _talk_to(ScriptedAgent(*text_reply(*deltas)))

    assert _texts(events, AgentDelta) == deltas
    assert _texts(events, AgentFinal) == ["Hello world. How are you? I am fine."]
    assert spoken == ["Hello world. ", "How are you? ", "I am fine."]


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(text_reply("Hello world"), id="no-punctuation"),
        pytest.param([AgentBridgeEvent(kind="text_delta", text="Hello world")], id="no-done"),
        pytest.param([AgentBridgeEvent(kind="done", text="Hello world")], id="only-done"),
    ],
)
async def test_the_whole_reply_is_spoken(reply: list[AgentBridgeEvent]) -> None:
    events, spoken = await _talk_to(ScriptedAgent(*reply))

    assert _texts(events, AgentFinal) == ["Hello world"]
    assert spoken == ["Hello world"]


async def test_the_steps_of_a_tool_call_are_events() -> None:
    events, spoken = await _talk_to(
        ScriptedAgent(
            AgentBridgeEvent(kind="tool_started", tool_name="calculator", call_id="call_abc"),
            AgentBridgeEvent(kind="tool_delta", call_id="call_abc", text="computing..."),
            AgentBridgeEvent(kind="tool_result", call_id="call_abc", result="42"),
            *text_reply("The result is 42."),
        )
    )

    [started] = [event for event in events if isinstance(event, ToolCallStarted)]
    assert (started.tool_name, started.call_id) == ("calculator", "call_abc")
    [delta] = [event for event in events if isinstance(event, ToolCallDelta)]
    assert delta.delta == "computing..."
    [result] = [event for event in events if isinstance(event, ToolCallResult)]
    assert result.result == "42"
    assert spoken == ["The result is 42."]


async def test_nothing_counts_after_the_done_event() -> None:
    runner = AgentRunner(
        ScriptedAgent(
            *text_reply("Alpha."),
            AgentBridgeEvent(kind="tool_started", tool_name="late_tool", call_id="call_late"),
            AgentBridgeEvent(kind="text_delta", text=" Beta."),
        )
    )

    events, spoken = await _talk_to(runner)

    assert _texts(events, AgentDelta) == ["Alpha."]
    assert _texts(events, AgentFinal) == ["Alpha."]
    assert not any(isinstance(event, ToolCallStarted) for event in events)
    assert spoken == ["Alpha."]
    assert runner.history[-1]["role"] == "assistant"
    assert runner.history[-1]["content"] == "Alpha."


async def test_a_structured_result_without_text_is_not_spoken() -> None:
    tts = FakeTTS()
    agent = ScriptedAgent(AgentBridgeEvent(kind="done", text="", structured_output={"answer": 42}))
    session = make_voice_session(agent, tts=tts)
    finals: list[AgentFinal] = []
    session.on(AgentFinal, finals.append)
    session._turn = TurnContext("test-turn", CancelToken())

    await session._spoken_reply.run("hello", token=None)

    assert [(final.text, final.structured_output) for final in finals] == [("", {"answer": 42})]
    assert tts.synthesized_texts == []


async def test_a_stream_that_goes_on_after_done_is_closed() -> None:
    class HangingAgent(_TestBridgeBase):
        closed = False

        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            try:
                for event in text_reply("Alpha."):
                    yield event
                await asyncio.Event().wait()
            finally:
                self.closed = True

    agent = HangingAgent()
    tts = FakeTTS()
    session = make_voice_session(agent, tts=tts, timeout_config=None)
    finals: list[AgentFinal] = []
    session.on(AgentFinal, finals.append)
    session._turn = TurnContext("test-turn", CancelToken())

    await asyncio.wait_for(session._spoken_reply.run("hello", token=None), timeout=5)

    assert [final.text for final in finals] == ["Alpha."]
    assert tts.synthesized_texts == ["Alpha."]
    assert agent.closed


async def test_the_last_words_do_not_wait_for_the_cleanup_of_the_agent() -> None:
    clean_up = asyncio.Event()

    class SlowCleanupAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            for event in text_reply("Hello world"):
                yield event
            await clean_up.wait()

    class ObservableTTS(FakeTTS):
        def __init__(self) -> None:
            super().__init__()
            self.started = asyncio.Event()

        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            self.started.set()
            async for event in super().synthesize(payload):
                yield event

    tts = ObservableTTS()
    session = make_voice_session(SlowCleanupAgent(), tts=tts)
    session._turn = TurnContext("test-turn", CancelToken())

    task = asyncio.create_task(session._spoken_reply.run("hello", token=None))
    await asyncio.wait_for(tts.started.wait(), timeout=5)
    clean_up.set()
    await task

    assert tts.synthesized_texts == ["Hello world"]


async def test_a_reply_that_ends_late_leaves_the_newer_turn_alone() -> None:
    class SlowTTS(FakeTTS):
        async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
            self.synthesized_texts.append(payload.text)
            await asyncio.sleep(0.05)
            yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())

    session = make_voice_session(SlowStreamingAgent(), tts=SlowTTS())
    old_turn = TurnContext("turn-old", CancelToken())
    session._turn = old_turn
    task = asyncio.create_task(session._spoken_reply.run("hello", token=None, turn=old_turn))
    await asyncio.sleep(0.01)
    session._turn = TurnContext("turn-new", CancelToken())

    await task

    assert session._turn.id == "turn-new"
