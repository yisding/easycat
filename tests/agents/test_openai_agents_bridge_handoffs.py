"""What a run of the OpenAI Agents SDK sends to the runner and leaves in the journal."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.agents import openai_agents
from easycat.agents.base import AgentTurnInput
from easycat.agents.openai_agents import OpenAIAgentsBridge
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecord
from tests.agents._recorder_support import make_recorder

_CALLER_ID = {"role": "system", "content": "Caller ID: +15551234567"}


def _agent(name: str) -> Any:
    return SimpleNamespace(name=name)


def _text(delta: str) -> Any:
    return SimpleNamespace(
        type="raw_response_event",
        data=SimpleNamespace(type="response.output_text.delta", delta=delta),
        item=None,
    )


def _item(type_: str, raw: dict[str, str], **fields: Any) -> Any:
    item = SimpleNamespace(type=type_, raw_item=SimpleNamespace(**raw), **fields)
    return SimpleNamespace(type="run_item_stream_event", data=None, item=item)


class _Runner:
    """Stands in for ``agents.Runner``, and for the result of ``run_streamed()``."""

    last_response_id = "resp-123"
    final_output = "hello"

    def __init__(self, *events: Any, last_agent: Any = None) -> None:
        self._events = events
        self.last_agent = last_agent
        self.last_input: Any = None

    def run_streamed(self, _agent: Any, input_data: Any, **_kwargs: Any) -> _Runner:
        self.last_input = input_data
        return self

    async def stream_events(self) -> AsyncIterator[Any]:
        for event in self._events:
            yield event

    def to_input_list(self) -> list[dict[str, str]]:
        return []


async def _run(
    monkeypatch: pytest.MonkeyPatch, agent: Any, runner: _Runner, turn: AgentTurnInput | str = "hi"
) -> list[JournalRecord]:
    monkeypatch.setattr(openai_agents, "Runner", runner)
    journal = InMemoryRingBuffer(capacity=1000)
    if isinstance(turn, str):
        turn = AgentTurnInput.from_text(turn)
    async for _ in OpenAIAgentsBridge(agent).invoke(turn, make_recorder(journal)):
        pass
    return journal.read()


async def test_a_handoff_leaves_one_agent_and_enters_the_next(monkeypatch) -> None:
    runner = _Runner(_text("hello"), last_agent=_agent("AgentB"))

    records = await _run(monkeypatch, _agent("AgentA"), runner)

    names = [record.name for record in records]
    handoff = names.index("framework_handoff")
    left, handed_over, entered = records[handoff - 1 : handoff + 2]
    assert [left.name, entered.name] == ["unit_exited", "unit_entered"]
    assert names.index("unit_exited") == handoff - 1
    # The agent that handed over is done, so its unit can be committed.
    assert left.data["committable"] is True
    assert handed_over.data["from_unit"] == "AgentA"
    assert handed_over.data["to_unit"] == "AgentB"


async def test_the_unit_can_be_committed_only_when_the_turn_ends(monkeypatch) -> None:
    agent = _agent("AgentA")

    records = await _run(monkeypatch, agent, _Runner(_text("hi"), last_agent=agent))

    assert "framework_handoff" not in [record.name for record in records]
    [entered] = [record for record in records if record.name == "unit_entered"]
    [left] = [record for record in records if record.name == "unit_exited"]
    assert entered.data["committable"] is False
    assert left.data["committable"] is True


async def test_tool_calls_before_a_handoff_are_recorded(monkeypatch) -> None:
    runner = _Runner(
        _item("tool_call_item", {"name": "get_weather", "call_id": "c1"}),
        _item("tool_call_output_item", {"call_id": "c1"}, output="sunny"),
        _text("The weather is sunny"),
        last_agent=_agent("AgentB"),
    )

    records = await _run(monkeypatch, _agent("AgentA"), runner)

    names = [record.name for record in records]
    assert names.count("tool_phase_changed") == 2
    assert "framework_handoff" in names


async def test_the_context_of_a_turn_reaches_the_runner(monkeypatch) -> None:
    runner = _Runner()

    await _run(
        monkeypatch,
        _agent("AgentA"),
        runner,
        AgentTurnInput.from_text("hi", context=[_CALLER_ID]),
    )

    assert runner.last_input == [_CALLER_ID, {"role": "user", "content": "hi"}]


def test_the_context_of_a_turn_does_not_repeat_the_history_of_the_bridge() -> None:
    bridge = OpenAIAgentsBridge(agent=_agent("AgentA"), use_previous_response_id=False)
    bridge._message_history = [{"role": "user", "content": "previous"}]

    input_data = bridge._build_input(
        AgentTurnInput.from_text(
            "next", context=[_CALLER_ID, {"role": "user", "content": "shadow previous"}]
        )
    )

    assert input_data == [
        _CALLER_ID,
        {"role": "user", "content": "previous"},
        {"role": "user", "content": "next"},
    ]
