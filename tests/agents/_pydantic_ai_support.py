"""Stand-ins for what PydanticAI streams, with the class names that the bridge goes by."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Self

from easycat.agents.pydantic_ai import PydanticAIBridge


@dataclass
class TextPart:
    content: str


@dataclass
class TextPartDelta:
    content_delta: str


@dataclass
class ToolCallPartDelta:
    args_delta: Any
    tool_call_id: str | None = None


@dataclass
class PartStartEvent:
    part: Any
    index: int = 0


@dataclass
class PartDeltaEvent:
    delta: Any
    index: int = 0


@dataclass
class ToolPart:
    """A part of a call, or of its result."""

    tool_name: str = "lookup"
    tool_call_id: str = "tc1"
    content: Any = None


@dataclass
class FunctionToolCallEvent:
    part: Any


@dataclass
class FunctionToolResultEvent:
    part: Any


@dataclass
class OutputToolCallEvent:
    part: Any


@dataclass
class OutputToolResultEvent:
    part: Any


class Stream:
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


def node(name: str, *events: Any) -> Any:
    """Make a node of a class called ``name`` that streams ``events``."""
    return type(name, (), {"stream": lambda self, ctx: Stream(events)})()


def text_node(*deltas: str) -> Any:
    return node("ModelRequestNode", *(PartDeltaEvent(TextPartDelta(text)) for text in deltas))


class _AgentRun(Stream):
    result = None
    ctx = None

    def __init__(self, nodes: Iterable[Any], output: Any, messages: list[Any]) -> None:
        super().__init__(nodes)
        self.output = output
        self._messages = messages

    def new_messages(self) -> list[Any]:
        return self._messages


class FakeAgent:
    """Runs through ``nodes`` in every turn, and keeps the arguments of the last run."""

    name = "TestAgent"
    model = "test-model"

    def __init__(self, *nodes: Any, output: Any = None, messages: list[Any] | None = None) -> None:
        self.run = _AgentRun(nodes, output, messages or [])
        self.message_history: Any = None
        self.toolsets: list[Any] | None = None

    def iter(
        self,
        _text: str,
        *,
        message_history: Any = None,
        toolsets: list[Any] | None = None,
        **_kwargs: Any,
    ) -> _AgentRun:
        self.message_history = message_history
        self.toolsets = toolsets
        return self.run


class FakeGraph:
    """Runs through ``nodes`` in every turn. ``outputs`` are those of the turns in order."""

    def __init__(
        self, *nodes: Any, outputs: Iterable[Any] = (), calls_handler: bool = True
    ) -> None:
        self.seen: dict[str, Any] = {}
        self._nodes = nodes
        self._outputs = iter(outputs)
        self._calls_handler = calls_handler

    def iter(self, state: Any = None, deps: Any = None, inputs: Any = None) -> Stream:
        self.seen = {"state": state, "deps": deps, "inputs": inputs}
        state._easycat_event_handler._was_called = self._calls_handler
        run: Any = Stream(self._nodes)
        run.result = None
        run.output = next(self._outputs, None)
        run.history = list(self._nodes) or None
        return run


@dataclass
class GraphState:
    value: str = ""
    _easycat_event_handler: Any = None


def graph_bridge(*nodes: Any, agents: list[Any] | None = None, **graph: Any) -> PydanticAIBridge:
    return PydanticAIBridge(
        graph=FakeGraph(*nodes, **graph),
        state_factory=GraphState,
        initial_node_factory=lambda text, state: nodes[0] if nodes else text,
        agents=agents,
    )
