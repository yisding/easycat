"""LangGraph bridge aclose()-propagation (barge-in) tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from easycat.agents.langgraph import LangGraphBridge
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.cancel import CancelToken
from easycat.journal import InMemoryRingBuffer
from easycat.session._run_context import RunContext
from easycat.session._stages.agent import AgentStage
from easycat.session._turn_context import TurnContext

from ._langgraph_bridge_support import (
    _content,
    _MockCompiledGraph,
    _MockMessage,
    _MockState,
    _model_stream,
    _node_start,
)


class TestLangGraphBridgeAclosePropagation:
    """A barge-in ``aclose()`` on the consumer side must propagate down
    the ``AgentStage → AgentRunner → LangGraphBridge`` generator chain so
    ``LangGraphBridge._drive_stream``'s ``BaseException`` cleanup commits
    the *partial* turn synchronously — before the follow-up
    ``apply_interruption()``.  ``invoke()`` yields *from* ``_drive_stream``
    via ``async for``, which does not forward the injected ``GeneratorExit``
    into it, so without an explicit ``aclose()`` the inner generator is only
    GC-finalized later and ``apply_interruption()`` runs first, rewriting
    the *previous* turn's assistant message instead of this one."""

    async def test_consumer_aclose_propagates_to_drive_stream_cleanup(self):
        class _CloseAwareEvents:
            def __init__(self) -> None:
                self.closed = False
                self._events = iter(
                    [
                        _node_start("answer", "n1"),
                        _model_stream("Hello world", run_id="m1", parent="n1", node="answer"),
                    ]
                )

            def __aiter__(self):
                return self

            async def __anext__(self) -> dict[str, Any]:
                try:
                    return next(self._events)
                except StopIteration as exc:
                    raise StopAsyncIteration from exc

            async def aclose(self) -> None:
                self.closed = True

        class _HangingGraph(_MockCompiledGraph):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.event_stream = _CloseAwareEvents()

            def astream_events(self, input: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
                return self.event_stream

        prior_ai = _MockMessage("assistant", "previous turn", message_id="prev")
        graph = _HangingGraph(state=_MockState(values={"messages": [prior_ai]}))
        bridge = LangGraphBridge(graph)
        runner = AgentRunner(bridge, AgentRunnerConfig(timeout=None))
        stage = AgentStage(runner)

        ctx = RunContext(
            run_id="r1",
            session_id="s1",
            runtime_mode="chained_pipeline",
            journal=InMemoryRingBuffer(capacity=1000),
        )
        turn = TurnContext(turn_id="t1", cancel_token=CancelToken())

        stream = stage.execute_streaming("hi", ctx, turn)
        # Consume up to the first delivered text delta.
        event = await anext(stream)
        while getattr(event, "kind", None) != "text_delta":
            event = await anext(stream)
        assert getattr(event, "text", "") == "Hello world"

        # Ordering guard: the partial turn is not committed yet; the prior
        # turn's AI message is still the tail of graph state.
        assert _content(graph._state.values["messages"][-1]) == "previous turn"
        assert graph.update_state_calls == []

        # Consumer breaks after the first delivered delta.  ``aclose()`` must
        # drive ``_drive_stream``'s cleanup synchronously; ``wait_for`` guards
        # against a non-propagated close hanging on ``Event().wait()``.
        await asyncio.wait_for(stream.aclose(), timeout=2.0)

        # The graph-owned iterator is closed as well: ``async for`` does not
        # forward a consumer's close into an arbitrary async iterator.
        assert graph.event_stream.closed

        # The partial turn was committed during aclose (BaseException arm),
        # appended after — not overwriting — the prior turn's message.
        msgs = graph._state.values["messages"]
        assert msgs[0] is prior_ai
        assert _content(msgs[-1]) == "Hello world"
        assert msgs[-1] is not prior_ai

        # apply_interruption truncates *this* turn; the prior turn is intact.
        bridge.apply_interruption("Hello world")
        await bridge.aclose()  # Writes the staged change.
        msgs = graph._state.values["messages"]
        assert _content(msgs[-1]) == "Hello world..."
        assert _content(msgs[0]) == "previous turn"
