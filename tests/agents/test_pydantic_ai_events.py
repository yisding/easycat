"""PydanticAI's stream events as EasyCat's, from an agent run and from the agents of a graph."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.agents._pydantic_ai_events import translate_event
from easycat.agents.base import AgentBridgeEvent, AgentTurnInput
from easycat.agents.pydantic_ai import PydanticAIBridge, _GraphEventHandler
from easycat.agents.text_stream import AgentTextStream
from easycat.journal import InMemoryRingBuffer
from tests.agents._pydantic_ai_support import (
    FakeAgent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    OutputToolCallEvent,
    OutputToolResultEvent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ToolCallPartDelta,
    ToolPart,
    node,
)
from tests.agents._recorder_support import make_recorder


def _tool_phases(journal: InMemoryRingBuffer) -> list[tuple[str, str, str]]:
    return [
        (record.data["phase"], record.data["tool_name"], record.data["call_id"])
        for record in journal.read()
        if record.name == "tool_phase_changed"
    ]


# ── Tools ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("call", "result"),
    [
        (FunctionToolCallEvent, FunctionToolResultEvent),
        (OutputToolCallEvent, OutputToolResultEvent),
    ],
)
@pytest.mark.parametrize(("content", "text"), [({"ok": True}, "{'ok': True}"), (None, "")])
def test_a_tool_call_starts_and_has_a_result(
    call: type[Any], result: type[Any], content: object, text: str
) -> None:
    journal = InMemoryRingBuffer(capacity=1000)
    recorder = make_recorder(journal)

    started = translate_event(call(ToolPart()), recorder)
    finished = translate_event(result(ToolPart(content=content)), recorder)

    assert started is not None and finished is not None
    assert (started.kind, started.tool_name, started.call_id) == ("tool_started", "lookup", "tc1")
    assert (finished.kind, finished.tool_name, finished.call_id) == (
        "tool_result",
        "lookup",
        "tc1",
    )
    assert finished.result == text
    assert _tool_phases(journal) == [("start", "lookup", "tc1"), ("result", "lookup", "tc1")]


async def test_a_tool_result_is_what_the_tool_returned() -> None:
    """``ToolReturn.content`` is extra text for the model, which the caller never asked for."""
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent, ToolReturn
    from pydantic_ai.models.test import TestModel

    agent = Agent(TestModel())

    @agent.tool_plain
    def price() -> str:
        return "forty two euros"

    @agent.tool_plain
    def stock() -> Any:
        return ToolReturn(return_value="nine left", content="Do not promise more.")

    events = [
        event
        async for event in PydanticAIBridge(agent=agent).invoke(
            AgentTurnInput(text="How much?"), make_recorder()
        )
    ]

    results = {event.tool_name: event.result for event in events if event.kind == "tool_result"}
    assert results == {"price": "forty two euros", "stock": "nine left"}


def test_the_arguments_of_a_tool_call_come_in_pieces() -> None:
    """Only the first piece names the call."""
    journal = InMemoryRingBuffer(capacity=1000)
    recorder = make_recorder(journal)
    tool_call_ids: dict[int, str] = {}

    pieces = [
        translate_event(PartDeltaEvent(delta, index=4), recorder, tool_call_ids=tool_call_ids)
        for delta in (
            ToolCallPartDelta("", tool_call_id="tc-split"),
            ToolCallPartDelta('{"city":'),
        )
    ]

    assert pieces[0] is None
    assert pieces[1] == AgentBridgeEvent(kind="tool_delta", text='{"city":', call_id="tc-split")
    assert _tool_phases(journal) == [("delta", "", "tc-split")]


def test_the_arguments_of_a_tool_call_may_be_a_dict() -> None:
    event = translate_event(PartDeltaEvent(ToolCallPartDelta({"city": "Tokyo"})))

    assert event == AgentBridgeEvent(kind="tool_delta", text='{"city": "Tokyo"}')


def test_the_event_for_a_final_result_says_nothing() -> None:
    FinalResultEvent = type("FinalResultEvent", (), {"tool_name": "final", "tool_call_id": "tc"})

    assert translate_event(FinalResultEvent()) is None


# ── Text ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("real", [False, True])
def test_the_start_of_a_text_part_holds_its_first_words(real: bool) -> None:
    messages: Any = SimpleNamespace(PartStartEvent=PartStartEvent, TextPart=TextPart)
    if real:
        messages = pytest.importorskip("pydantic_ai.messages")

    event = translate_event(
        messages.PartStartEvent(index=0, part=messages.TextPart(content="Loverboy"))
    )

    assert event == AgentBridgeEvent(kind="text_replace", text="Loverboy", part_index=0)


def test_a_part_that_starts_again_replaces_its_text() -> None:
    stream = AgentTextStream()

    for text, whole in [("stale", "stale"), ("correct", "correct"), ("", "")]:
        event = translate_event(PartStartEvent(TextPart(text), index=2))
        assert event is not None
        stream.apply(event)
        assert stream.text == whole


async def test_the_next_response_of_an_agent_does_not_replace_the_last() -> None:
    """PydanticAI counts the parts of each response from zero."""
    agent = FakeAgent(
        node(
            "ModelRequestNode",
            PartStartEvent(TextPart("stale")),
            PartStartEvent(TextPart("Let me check.")),
        ),
        node(
            "ModelRequestNode",
            PartStartEvent(TextPart("It is sunny.")),
            PartDeltaEvent(TextPartDelta(" Enjoy.")),
        ),
    )

    events = [
        event
        async for event in PydanticAIBridge(agent=agent).invoke(
            AgentTurnInput.from_text("hi"), make_recorder()
        )
    ]

    assert [(event.kind, event.text, event.part_index) for event in events] == [
        ("text_replace", "stale", 0),
        ("text_replace", "Let me check.", 0),
        ("text_replace", "It is sunny.", 1),
        ("text_delta", " Enjoy.", 1),
        ("done", "Let me check.It is sunny. Enjoy.", None),
    ]


# ── The handler for the agents of a graph ────────────────────────


async def test_the_handler_adds_up_the_text_of_an_agent() -> None:
    handler = _GraphEventHandler(make_recorder())

    async def events() -> Any:
        yield PartStartEvent(TextPart("stale"), index=1)
        yield PartStartEvent(TextPart("correct"), index=1)
        yield PartDeltaEvent(TextPartDelta(" result"), index=1)

    await handler(object(), events())

    assert handler.was_called
    assert [event.kind for event in handler.drain()] == [
        "text_replace",
        "text_replace",
        "text_delta",
    ]
    assert handler.accumulated_text == "correct result"


async def test_agents_that_run_at_once_do_not_mix_their_text() -> None:
    handler = _GraphEventHandler(make_recorder())
    second_started = asyncio.Event()

    async def first() -> Any:
        yield PartStartEvent(TextPart("first"))
        await second_started.wait()
        yield PartDeltaEvent(TextPartDelta(" one"))

    async def second() -> Any:
        yield PartStartEvent(TextPart("second"))
        second_started.set()
        yield PartDeltaEvent(TextPartDelta(" two"))

    await asyncio.gather(handler(object(), first()), handler(object(), second()))

    parts = {event.text: event.part_index for event in handler.drain()}
    assert parts["first"] == parts[" one"]
    assert parts["second"] == parts[" two"]
    assert parts["first"] != parts["second"]
    assert handler.accumulated_text == "first onesecond two"


async def test_the_handler_records_what_the_model_used() -> None:
    journal = InMemoryRingBuffer(capacity=1000)
    handler = _GraphEventHandler(make_recorder(journal))
    ctx = SimpleNamespace(usage={"request_tokens": 11, "response_tokens": 4}, model="graph-model")

    async def no_events() -> Any:
        for event in ():
            yield event

    await handler(ctx, no_events())

    [usage] = [record.data for record in journal.read() if record.name == "agent_usage"]
    assert (usage["model"], usage["input_tokens"], usage["output_tokens"]) == (
        "graph-model",
        11,
        4,
    )
