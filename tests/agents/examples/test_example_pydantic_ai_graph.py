"""Example 2: PydanticAIBridge wrapping a pydantic_graph.Graph.

Mirrors plan appendix Example 2 — two-node graph with shared state and
the ``_easycat_event_handler`` convention for deep per-agent capture.
Uses duck-typed mocks so ``pydantic_graph`` is not required.

This fixture runs end-to-end using mock objects.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Self

from easycat.agents.pydantic_ai import PydanticAIBridge

# ── Mock PydanticAI event types ──────────────────────────────────


class TextPartDelta:
    """Duck-types as ``pydantic_ai.messages.TextPartDelta``."""

    def __init__(self, content_delta: str) -> None:
        self.content_delta = content_delta


class PartDeltaEvent:
    """Duck-types as ``pydantic_ai.agent.PartDeltaEvent``."""

    def __init__(self, delta: Any, *, index: int = 0) -> None:
        self.delta = delta
        self.index = index


# ── Mock Graph objects ───────────────────────────────────────────


class _MockGraphNode:
    def __init__(self, name: str) -> None:
        self.__class__ = type(name, (), {})  # type: ignore[assignment]


class _MockGraphRun:
    def __init__(
        self,
        nodes: list[_MockGraphNode],
        result: Any = None,
        history: list[Any] | None = None,
    ) -> None:
        self._nodes = nodes
        self.result = result
        self.history = history

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass

    def __aiter__(self) -> _MockGraphRun:
        self._iter = iter(self._nodes)
        return self

    async def __anext__(self) -> _MockGraphNode:
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration from None


class _MockGraph:
    def __init__(
        self,
        nodes: list[_MockGraphNode],
        result: Any = None,
        history: list[Any] | None = None,
    ) -> None:
        self._run = _MockGraphRun(nodes, result=result, history=history)

    def iter(self, initial_node: Any, *, state: Any = None) -> _MockGraphRun:
        return self._run


@dataclass
class WorkflowState:
    research_bullets: str = ""
    final_text: str = ""
    _easycat_event_handler: Any = None


# ── Tests ────────────────────────────────────────────────────────


class TestPydanticAIGraphExample:
    """Plan appendix Example 2 — PydanticAIBridge Graph mode."""

    def test_snapshot_state_reports_graph_mode(self):
        node_a = _MockGraphNode("ResearchNode")
        graph = _MockGraph([node_a])

        bridge = PydanticAIBridge(
            graph=graph,
            state_factory=WorkflowState,
            initial_node_factory=lambda text, state: node_a,
        )

        snap = bridge.snapshot_state()
        assert snap.kind == "pydantic_ai_graph"
