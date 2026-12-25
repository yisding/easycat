"""What a run of a PydanticAI agent or graph sends, yields and leaves in the journal.

The nodes and events are stand-ins with the class names the bridge goes by.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Self

import pytest

from easycat.agents import pydantic_ai
from easycat.agents.base import (
    AgentTurnInput,
    BridgeConfigurationError,
    ConventionViolationError,
)
from easycat.agents.pydantic_ai import PydanticAIBridge
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecord
from tests.agents._recorder_support import make_recorder


@dataclass
class TextPartDelta:
    content_delta: str


@dataclass
class PartDeltaEvent:
    delta: Any
    index: int = 0


@dataclass
class FunctionToolCallEvent:
    part: Any


@dataclass
class FunctionToolResultEvent:
    part: Any


class _Stream:
    """An async context manager to iterate over, as ``iter()`` and ``stream()`` return."""

    def __init__(self, items: Iterable[Any]) -> None:
        self._items = list(items)

    async def __aenter__(self) -> Self:
        self._left = iter(self._items)
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Any:
        for item in self._left:
            return item
        raise StopAsyncIteration


def _node(name: str, *events: Any) -> Any:
    """Make a node of a class called ``name`` that streams ``events``."""
    return type(name, (), {"stream": lambda self, ctx: _Stream(events)})()


def _text_node(*deltas: str) -> Any:
    return _node("ModelRequestNode", *(PartDeltaEvent(TextPartDelta(text)) for text in deltas))


class _AgentRun(_Stream):
    result = None
    ctx = None

    def __init__(self, nodes: Iterable[Any], output: Any, messages: list[Any]) -> None:
        super().__init__(nodes)
        self.output = output
        self._messages = messages

    def new_messages(self) -> list[Any]:
        return self._messages


class _Agent:
    name = "TestAgent"

    def __init__(self, *nodes: Any, output: Any = None, messages: list[Any] | None = None) -> None:
        self._run = _AgentRun(nodes, output, messages or [])
        self.message_history: Any = None

    def iter(self, _text: str, *, message_history: Any = None, **_kwargs: Any) -> _AgentRun:
        self.message_history = message_history
        return self._run


class _Graph:
    def __init__(self, *nodes: Any, calls_handler: bool = True) -> None:
        self._run = _Stream(nodes)
        self._run.result = None
        self._run.history = list(nodes)
        self._calls_handler = calls_handler

    def iter(self, _initial_node: Any, *, state: Any = None) -> _Stream:
        state._easycat_event_handler._was_called = self._calls_handler
        return self._run


@dataclass
class _GraphState:
    value: str = ""
    _easycat_event_handler: Any = None


def _graph_bridge(*nodes: Any, **graph_settings: Any) -> PydanticAIBridge:
    return PydanticAIBridge(
        graph=_Graph(*nodes, **graph_settings),
        state_factory=_GraphState,
        initial_node_factory=lambda text, state: nodes[0],
    )


async def _records(bridge: PydanticAIBridge) -> list[JournalRecord]:
    journal = InMemoryRingBuffer(capacity=1000)
    async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder(journal)):
        pass
    return journal.read()


# Agents


async def test_the_tool_calls_of_a_run_are_recorded_in_the_unit_of_the_agent() -> None:
    part = SimpleNamespace(tool_name="get_weather", tool_call_id="tc1", content="sunny")
    agent = _Agent(
        _text_node("Hello ", "world"),
        _node("CallToolsNode", FunctionToolCallEvent(part), FunctionToolResultEvent(part)),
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
    bridge = PydanticAIBridge(agent=_Agent(_text_node("Hello ", "world"), output="Hello world"))

    events = [
        event async for event in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder())
    ]

    assert [event.text for event in events if event.kind == "text_delta"] == ["Hello ", "world"]
    assert [event.kind for event in events].count("done") == 1


async def test_the_context_of_a_turn_is_message_history(monkeypatch) -> None:
    monkeypatch.setattr(
        pydantic_ai, "_pydantic_message_from_context", lambda item: {"converted": item}
    )
    agent = _Agent(_text_node())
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
    agent = _Agent(_text_node(), messages=messages)
    bridge = PydanticAIBridge(agent=agent)

    async def turn(session_id: str) -> Any:
        recorder = make_recorder(session_id=session_id)
        async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), recorder):
            pass
        return agent.message_history

    await turn("victim")
    assert await turn("attacker") is None
    assert await turn("victim") == messages


# Graphs


async def test_each_node_of_a_graph_is_a_unit_that_hands_over_to_the_next() -> None:
    bridge = _graph_bridge(_node("ClassifierNode"), _node("ResponderNode"))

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


async def test_the_history_of_a_graph_run_is_a_snapshot() -> None:
    records = await _records(_graph_bridge(_node("NodeA")))

    snapshot = next(record for record in records if record.name == "state_snapshot")
    assert snapshot.data["state_ref"].startswith("graph-history-")


async def test_one_session_never_sees_the_graph_state_of_another() -> None:
    node = _node("StatefulNode")
    states: list[_GraphState] = []

    def state_factory() -> _GraphState:
        states.append(_GraphState())
        return states[-1]

    def initial_node_factory(text: str, state: _GraphState) -> Any:
        state.value = f"{state.value}|{text}" if state.value else text
        return node

    bridge = PydanticAIBridge(
        graph=_Graph(node),
        state_factory=state_factory,
        initial_node_factory=initial_node_factory,
    )

    for session_id, text in [("s1", "secret"), ("s2", "attack"), ("s1", "follow-up")]:
        recorder = make_recorder(session_id=session_id)
        async for _ in bridge.invoke(AgentTurnInput.from_text(text), recorder):
            pass

    assert [state.value for state in states if state.value] == ["secret|follow-up", "attack"]
    assert bridge.snapshot_state().fields["session_count"] == 2


def test_a_snapshot_copies_a_small_graph_state_and_names_a_large_one() -> None:
    bridge = _graph_bridge(_node("Node"))

    bridge._state = _GraphState(value="small")
    assert "state" in bridge.snapshot_state().fields

    bridge._state = _GraphState(value="x" * 500_000)
    fields = bridge.snapshot_state().fields
    assert fields["state_summary"] == "_GraphState"
    assert "state" not in fields
    assert len(json.dumps(fields)) < 4096


def test_a_graph_state_must_have_a_place_for_the_event_handler() -> None:
    @dataclass
    class NoHandler:
        value: str = ""

    with pytest.raises(BridgeConfigurationError, match="_easycat_event_handler"):
        PydanticAIBridge(
            graph=_Graph(), state_factory=NoHandler, initial_node_factory=lambda text, state: None
        )


async def test_a_graph_must_call_the_event_handler() -> None:
    with pytest.raises(ConventionViolationError, match="_easycat_event_handler"):
        await _records(_graph_bridge(_node("SomeNode"), calls_handler=False))
