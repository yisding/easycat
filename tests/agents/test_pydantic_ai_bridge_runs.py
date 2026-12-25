"""What a run of a PydanticAI agent or graph sends, yields and leaves in the journal."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from easycat.agents import pydantic_ai
from easycat.agents.base import (
    AgentBridgeEvent,
    AgentTurnInput,
    BridgeConfigurationError,
    ConventionViolationError,
)
from easycat.agents.pydantic_ai import PydanticAIBridge
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecord
from tests.agents._pydantic_ai_support import (
    FakeAgent,
    FakeGraph,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    GraphState,
    PartDeltaEvent,
    TextPartDelta,
    ToolPart,
    graph_bridge,
    node,
    text_node,
)
from tests.agents._recorder_support import make_recorder


async def _events(bridge: PydanticAIBridge, *, session_id: str = "s1") -> list[AgentBridgeEvent]:
    recorder = make_recorder(session_id=session_id)
    return [event async for event in bridge.invoke(AgentTurnInput.from_text("hi"), recorder)]


async def _records(bridge: PydanticAIBridge) -> list[JournalRecord]:
    journal = InMemoryRingBuffer(capacity=1000)
    async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder(journal)):
        pass
    return journal.read()


# ── Agents ───────────────────────────────────────────────────────


async def test_the_tool_calls_of_a_run_are_recorded_in_the_unit_of_the_agent() -> None:
    part = ToolPart(content="sunny")
    agent = FakeAgent(
        text_node("Hello ", "world"),
        node("CallToolsNode", FunctionToolCallEvent(part), FunctionToolResultEvent(part)),
        output="Hello world",
    )

    records = await _records(PydanticAIBridge(agent=agent))

    assert [record.name for record in records] == [
        "unit_entered",
        "tool_phase_changed",
        "tool_phase_changed",
        "unit_exited",
    ]
    assert [record.data["phase"] for record in records[1:3]] == ["start", "result"]
    assert records[0].data["committable"] is False
    assert records[-1].data["committable"] is True


async def test_text_is_yielded_as_it_arrives() -> None:
    bridge = PydanticAIBridge(agent=FakeAgent(text_node("Hello ", "world"), output="Hello world"))

    events = await _events(bridge)

    assert [(event.kind, event.text) for event in events] == [
        ("text_delta", "Hello "),
        ("text_delta", "world"),
        ("done", "Hello world"),
    ]


async def test_a_real_agent_streams_its_text() -> None:
    pytest.importorskip("pydantic_ai")
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    events = await _events(
        PydanticAIBridge(agent=Agent(TestModel(custom_output_text="hello from v2")))
    )

    assert [(event.kind, event.text, event.part_index) for event in events] == [
        ("text_replace", "", 0),
        ("text_delta", "hello ", 0),
        ("text_delta", "from ", 0),
        ("text_delta", "v2", 0),
        ("done", "hello from v2", None),
    ]
    assert events[-1].structured_output == "hello from v2"


@pytest.mark.parametrize("in_a_graph", [False, True])
async def test_an_output_without_text_is_spoken(in_a_graph: bool) -> None:
    output = {"intent": "capture"}
    if in_a_graph:
        bridge = graph_bridge(outputs=[output])
    else:
        bridge = PydanticAIBridge(agent=FakeAgent(output=output))

    [done] = await _events(bridge)

    assert (done.kind, done.text) == ("done", "{'intent': 'capture'}")
    assert done.structured_output == output


async def test_a_run_records_what_the_model_used() -> None:
    agent = FakeAgent()
    agent.run.usage = lambda: {  # type: ignore[attr-defined]
        "request_tokens": 23,
        "response_tokens": 9,
        "cache_read_tokens": 6,
    }

    records = await _records(PydanticAIBridge(agent=agent))

    [usage] = [record.data for record in records if record.name == "agent_usage"]
    assert usage == {
        "run_id": "r1",
        "provider": "pydantic_ai",
        "model": "test-model",
        "input_tokens": 23,
        "output_tokens": 9,
        "cached_input_tokens": 6,
    }


async def test_the_context_of_a_turn_is_message_history(monkeypatch) -> None:
    monkeypatch.setattr(
        pydantic_ai, "_pydantic_message_from_context", lambda item: {"converted": item}
    )
    agent = FakeAgent(text_node())
    caller_id = {"role": "system", "content": "Caller ID: +15551234567"}

    async for _ in PydanticAIBridge(agent=agent).invoke(
        AgentTurnInput.from_text("hi", context=[caller_id]), make_recorder()
    ):
        pass

    assert agent.message_history == [{"converted": caller_id}]


async def test_one_session_never_sees_the_messages_of_another() -> None:
    messages = [
        {"role": "user", "content": "victim secret: SSN=123-45-6789"},
        {"role": "assistant", "content": "stored"},
    ]
    agent = FakeAgent(text_node(), messages=messages)
    bridge = PydanticAIBridge(agent=agent)

    async def turn(session_id: str) -> Any:
        recorder = make_recorder(session_id=session_id)
        async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), recorder):
            pass
        return agent.message_history

    await turn("victim")
    assert await turn("attacker") is None
    assert await turn("victim") == messages


# ── Graphs ───────────────────────────────────────────────────────


async def test_each_node_of_a_graph_is_a_unit_that_hands_over_to_the_next() -> None:
    bridge = graph_bridge(node("ClassifierNode"), node("ResponderNode"))

    records = await _records(bridge)

    units = [record for record in records if record.name != "state_snapshot"]
    assert [record.name for record in units] == [
        "unit_entered",
        "unit_exited",
        "framework_handoff",
        "unit_entered",
        "unit_exited",
    ]
    classifier, classifier_left, handoff, responder, responder_left = units
    assert classifier.data["display_name"] == "ClassifierNode"
    assert responder.data["display_name"] == "ResponderNode"
    assert classifier_left.data["committable"] is responder_left.data["committable"] is True
    assert handoff.data["from_unit"] == "ClassifierNode"
    assert handoff.data["to_unit"] == "ResponderNode"
    # No other record comes between the two units.
    assert records.index(responder) == records.index(classifier_left) + 2
    assert bridge.snapshot_state().fields["active_node"] == "ResponderNode"


async def test_the_next_session_does_not_hear_the_output_of_the_last() -> None:
    bridge = graph_bridge(outputs=[{"utterance": "first"}, None])

    first = await _events(bridge, session_id="s1")
    second = await _events(bridge, session_id="s2")

    assert first[-1].structured_output == {"utterance": "first"}
    assert second[-1].structured_output is None
    assert second[-1].text == ""


@pytest.mark.parametrize("by_keyword", [True, False])
async def test_a_graph_takes_its_input_by_keyword_or_by_position(by_keyword: bool) -> None:
    class PositionalGraph(FakeGraph):
        def iter(self, initial_node: Any, *, state: Any = None) -> Any:  # type: ignore[override]
            return super().iter(state=state, inputs=initial_node)

    graph = FakeGraph() if by_keyword else PositionalGraph()
    state, deps = GraphState(), object()
    bridge = PydanticAIBridge(
        graph=graph,
        deps=deps,
        state_factory=lambda: state,
        initial_node_factory=lambda text, _state: f"node for {text}",
    )

    await _events(bridge)

    assert graph.seen["inputs"] == "node for hi"
    assert graph.seen["state"] is state
    assert graph.seen["deps"] is (deps if by_keyword else None)


async def test_the_history_of_a_graph_run_is_a_snapshot() -> None:
    records = await _records(graph_bridge(node("NodeA")))

    snapshot = next(record for record in records if record.name == "state_snapshot")
    assert snapshot.data["state_ref"].startswith("graph-history-")


async def test_one_session_never_sees_the_graph_state_of_another() -> None:
    only_node = node("StatefulNode")
    states: list[GraphState] = []

    def state_factory() -> GraphState:
        states.append(GraphState())
        return states[-1]

    def initial_node_factory(text: str, state: GraphState) -> Any:
        state.value = f"{state.value}|{text}" if state.value else text
        return only_node

    bridge = PydanticAIBridge(
        graph=FakeGraph(only_node),
        state_factory=state_factory,
        initial_node_factory=initial_node_factory,
    )

    for session_id, text in [("s1", "secret"), ("s2", "attack"), ("s1", "follow-up")]:
        recorder = make_recorder(session_id=session_id)
        async for _ in bridge.invoke(AgentTurnInput.from_text(text), recorder):
            pass

    assert [state.value for state in states if state.value] == ["secret|follow-up", "attack"]
    assert bridge.snapshot_state().fields["session_count"] == 2


def test_a_snapshot_of_the_graph_state_holds_no_secret() -> None:
    class Opaque:
        def __str__(self) -> str:
            return "OPAQUE_SECRET"

    @dataclass
    class State:
        _easycat_event_handler: Any = None
        api_key: str = "KEY_SECRET"
        auth: str = "AUTH_SECRET"
        author: str = "Ada"
        apiVersion: str = "v1"
        keyboardLayout: str = "dvorak"
        opaque: Any = field(default_factory=Opaque)

    bridge = graph_bridge()
    bridge._state = State()
    fields = bridge.snapshot_state().fields

    assert fields["state"] == {
        "author": "Ada",
        "apiVersion": "v1",
        "keyboardLayout": "dvorak",
        "opaque": "[UNSERIALIZABLE]",
    }
    assert "SECRET" not in json.dumps(fields)


def test_a_snapshot_copies_a_small_graph_state_and_names_a_large_one() -> None:
    bridge = graph_bridge(node("Node"))

    bridge._state = GraphState(value="small")
    assert "state" in bridge.snapshot_state().fields

    bridge._state = GraphState(value="x" * 500_000)
    fields = bridge.snapshot_state().fields
    assert fields["state_summary"] == "GraphState"
    assert "state" not in fields
    assert len(json.dumps(fields)) < 4096


def test_a_graph_state_must_have_a_place_for_the_event_handler() -> None:
    @dataclass
    class NoHandler:
        value: str = ""

    with pytest.raises(BridgeConfigurationError, match="_easycat_event_handler"):
        PydanticAIBridge(
            graph=FakeGraph(),
            state_factory=NoHandler,
            initial_node_factory=lambda text, state: None,
        )


async def test_a_graph_must_call_the_event_handler() -> None:
    with pytest.raises(ConventionViolationError, match="_easycat_event_handler"):
        await _records(graph_bridge(node("SomeNode"), calls_handler=False))


async def _text(text: str) -> AsyncIterator[PartDeltaEvent]:
    yield PartDeltaEvent(TextPartDelta(text))


async def test_a_real_graph_streams_the_text_of_its_agents() -> None:
    pydantic_graph = pytest.importorskip("pydantic_graph")
    if not hasattr(pydantic_graph, "GraphBuilder"):
        pytest.skip("GraphBuilder requires PydanticGraph v2")
    from pydantic_graph import BaseNode, End, GraphBuilder, GraphRunContext
    from pydantic_graph.step import NodeStep

    @dataclass
    class State:
        seen: list[str] = field(default_factory=list)
        _easycat_event_handler: Any = None

    class Start(BaseNode[State, None, str]):
        async def run(self, ctx: GraphRunContext[State, None]) -> Any:
            ctx.state.seen.append("start")
            await ctx.state._easycat_event_handler(ctx, _text("start "))
            return Finish()

    class Finish(BaseNode[State, None, str]):
        async def run(self, ctx: GraphRunContext[State, None]) -> Any:
            ctx.state.seen.append("finish")
            await ctx.state._easycat_event_handler(ctx, _text("finish"))
            return End("graph-output")

    builder = GraphBuilder(
        state_type=State,
        deps_type=type(None),
        input_type=Start,
        output_type=str,
    )
    start_step = NodeStep(Start)
    finish_step = NodeStep(Finish)
    builder.add(builder.edge_from(builder.start_node).to(start_step))
    builder.add(builder.edge_from(start_step).to(finish_step))
    builder.add(builder.edge_from(finish_step).to(builder.end_node))
    graph = builder.build(validate_graph_structure=False)
    state = State()
    bridge = PydanticAIBridge(
        graph=graph,
        state_factory=lambda: state,
        initial_node_factory=lambda text, _state: Start(),
    )
    journal = InMemoryRingBuffer(capacity=1000)

    events = [
        event
        async for event in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder(journal))
    ]

    assert state.seen == ["start", "finish"]
    assert [(event.kind, event.text) for event in events] == [
        ("text_delta", "start "),
        ("text_delta", "finish"),
        ("done", "start finish"),
    ]
    assert events[-1].structured_output == "graph-output"

    entered = [
        record.data["display_name"] for record in journal.read() if record.name == "unit_entered"
    ]
    assert entered == ["Start", "Finish"]
