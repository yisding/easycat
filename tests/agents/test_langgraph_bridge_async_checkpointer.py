"""Async-first LangGraph checkpointer access and degradation visibility."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from tests.agents._recorder_support import make_recorder

from ._langgraph_bridge_support import (
    AgentTurnInput,
    BridgeInputError,
    InMemoryRingBuffer,
    LangGraphBridge,
    _MockCompiledGraph,
    _MockMessage,
    _MockState,
    _model_stream,
)


class _AnsweredGraph(_MockCompiledGraph):
    def __init__(self) -> None:
        state = _MockState(
            values={
                "messages": [
                    _MockMessage("user", "question"),
                    _MockMessage("assistant", "partial answer", message_id="answer"),
                ]
            }
        )
        super().__init__([_model_stream("partial answer")], state=state)


@pytest.mark.asyncio
async def test_a_staged_rewrite_is_written_before_the_next_turn() -> None:
    graph = _AnsweredGraph()
    bridge = LangGraphBridge(graph)

    async for _ in bridge.invoke(AgentTurnInput.from_text("one"), make_recorder()):
        pass

    bridge.apply_interruption("partial")
    bridge.apply_interruption("", note="[user interrupted]")
    assert graph.update_state_calls == []

    async for _ in bridge.invoke(AgentTurnInput.from_text("two"), make_recorder()):
        pass

    assert len(graph.update_state_calls) == 2
    assert graph._state.values["messages"][-2].content == "partial..."
    note = graph._state.values["messages"][-1]
    note_content = note.get("content") if isinstance(note, dict) else note.content
    assert note_content == "[user interrupted]"


@pytest.mark.asyncio
async def test_aclose_flushes_final_rewrite_and_interruption_note() -> None:
    graph = _AnsweredGraph()
    bridge = LangGraphBridge(graph)
    async for _ in bridge.invoke(AgentTurnInput.from_text("one"), make_recorder()):
        pass

    bridge.apply_interruption("partial")
    bridge.apply_interruption("", note="[user interrupted]")

    await bridge.aclose()

    assert len(graph.update_state_calls) == 2
    assert graph._state.values["messages"][-2].content == "partial..."
    note = graph._state.values["messages"][-1]
    note_content = note.get("content") if isinstance(note, dict) else note.content
    assert note_content == "[user interrupted]"
    assert bridge._pending_state_mutations == []


@pytest.mark.asyncio
async def test_async_interruption_boundary_waits_for_persisted_state() -> None:
    graph = _AnsweredGraph()
    journal = InMemoryRingBuffer(capacity=100)
    recorder = make_recorder(journal)
    bridge = LangGraphBridge(graph)
    async for _ in bridge.invoke(AgentTurnInput.from_text("one"), recorder):
        pass

    bridge.apply_interruption("partial", recorder=recorder)

    names = [record.name for record in journal.read()]
    assert "state_committed" in names
    assert "cancellation_boundary" not in names
    assert graph._state.values["messages"][-1].content == "partial answer"

    await bridge.aclose()

    records = journal.read()
    names = [record.name for record in records]
    assert "cancellation_boundary" in names
    boundary = next(record for record in records if record.name == "cancellation_boundary")
    assert boundary.data["boundary_reason"] == "interrupt_truncate"
    assert graph._state.values["messages"][-1].content == "partial..."


class _FailingAsyncUpdateGraph(_AnsweredGraph):
    async def aupdate_state(
        self,
        config: dict[str, Any],
        values: dict[str, Any],
    ) -> dict[str, Any]:
        raise RuntimeError("async state update failed")


@pytest.mark.asyncio
async def test_async_interruption_failure_records_failure_without_success_boundary() -> None:
    graph = _FailingAsyncUpdateGraph()
    journal = InMemoryRingBuffer(capacity=100)
    recorder = make_recorder(journal)
    bridge = LangGraphBridge(graph)
    async for _ in bridge.invoke(AgentTurnInput.from_text("one"), recorder):
        pass

    bridge.apply_interruption("partial", recorder=recorder)
    assert graph._state.values["messages"][-1].content == "partial answer"

    with pytest.raises(RuntimeError, match="async state update failed"):
        await bridge.aclose()

    names = [record.name for record in journal.read()]
    assert "state_committed" in names
    assert "interruption_apply_failed" in names
    assert "cancellation_boundary" not in names
    assert graph._state.values["messages"][-1].content == "partial answer"
    assert bridge._pending_state_mutations == []


class _FailsOnceAsyncUpdateGraph(_AnsweredGraph):
    failures_left = 1

    async def aupdate_state(
        self,
        config: dict[str, Any],
        values: dict[str, Any],
    ) -> dict[str, Any]:
        if self.failures_left:
            self.failures_left -= 1
            raise RuntimeError("async state update failed")
        return await super().aupdate_state(config, values)


@pytest.mark.asyncio
async def test_async_interruption_without_a_recorder_is_retried_after_a_failed_write() -> None:
    graph = _FailsOnceAsyncUpdateGraph()
    bridge = LangGraphBridge(graph)
    async for _ in bridge.invoke(AgentTurnInput.from_text("one"), make_recorder()):
        pass

    bridge.apply_interruption("partial")
    with pytest.raises(RuntimeError, match="async state update failed"):
        await bridge.aclose()

    await bridge.aclose()

    assert graph._state.values["messages"][-1].content == "partial..."
    assert bridge._pending_state_mutations == []


@pytest.mark.asyncio
async def test_reset_preserves_pending_write_for_original_thread() -> None:
    graph = _AnsweredGraph()
    bridge = LangGraphBridge(graph)
    async for _ in bridge.invoke(AgentTurnInput.from_text("one"), make_recorder()):
        pass
    original_thread_id = bridge._thread_id

    bridge.replace_last_assistant_text("normalized")
    bridge.reset()
    assert bridge._thread_id != original_thread_id

    await bridge.aclose()

    config, _values = graph.update_state_calls[-1]
    assert config["configurable"]["thread_id"] == original_thread_id
    assert graph._state.values["messages"][-1].content == "normalized"
    assert bridge._last_checkpoint_id is None


class _SyncSaverGraph(_AnsweredGraph):
    """A graph with a saver such as ``SqliteSaver``, whose async methods raise."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: dict[str, int] = {}

    async def aget_state(self, config: dict[str, Any]) -> _MockState:
        raise NotImplementedError

    async def aupdate_state(self, config: dict[str, Any], values: dict[str, Any]) -> Any:
        raise NotImplementedError

    async def aget_state_history(self, config: dict[str, Any]) -> AsyncIterator[_MockState]:
        raise NotImplementedError
        yield

    def get_state(self, config: dict[str, Any]) -> _MockState:
        self.calls["get_state"] = threading.get_ident()
        return self._state

    def update_state(self, config: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        self.calls["update_state"] = threading.get_ident()
        return {"configurable": {"checkpoint_id": "cp-2"}}

    def get_state_history(self, config: dict[str, Any]) -> Iterator[_MockState]:
        self.calls["get_state_history"] = threading.get_ident()
        return iter([self._state])


@pytest.mark.asyncio
async def test_a_sync_saver_is_called_outside_the_event_loop_thread() -> None:
    graph = _SyncSaverGraph()
    bridge = LangGraphBridge(graph)

    async for _ in bridge.invoke(AgentTurnInput.from_text("question"), make_recorder()):
        pass
    bridge.apply_interruption("partial")
    await bridge.aclose()

    assert set(graph.calls) == {"get_state", "get_state_history", "update_state"}
    assert threading.get_ident() not in graph.calls.values()
    assert bridge._last_checkpoint_id == "cp-2"


class _BrokenAsyncGraph(_AnsweredGraph):
    async def aget_state(self, config: dict[str, Any]) -> _MockState:
        raise RuntimeError("async checkpointer unavailable")


@pytest.mark.asyncio
async def test_async_state_failure_is_recorded_in_the_framework_journal() -> None:
    journal = InMemoryRingBuffer(capacity=100)
    bridge = LangGraphBridge(_BrokenAsyncGraph())

    async for _ in bridge.invoke(AgentTurnInput.from_text("question"), make_recorder(journal)):
        pass

    framework_errors = [record for record in journal.read() if record.name == "framework_error"]
    assert framework_errors
    assert framework_errors[-1].error is not None
    assert framework_errors[-1].error.message == "async checkpointer unavailable"


@pytest.mark.asyncio
async def test_a_real_compiled_graph_answers_and_keeps_its_history() -> None:
    pytest.importorskip("langgraph")
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, MessagesState, StateGraph

    async def answer(state: MessagesState) -> dict[str, list[AIMessage]]:
        return {"messages": [AIMessage(content="real graph answer")]}

    builder = StateGraph(MessagesState)
    builder.add_node("answer", answer)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    bridge = LangGraphBridge(builder.compile(checkpointer=InMemorySaver()))

    events = [
        event
        async for event in bridge.invoke(AgentTurnInput.from_text("question"), make_recorder())
    ]

    assert events[-1].kind == "done"
    assert events[-1].text == "real graph answer"


def test_real_checkpointer_with_no_state_api_is_rejected() -> None:
    pytest.importorskip("langgraph")
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.graph import END, START, StateGraph

    class EmptySaver(BaseCheckpointSaver):
        pass

    builder = StateGraph(dict)
    builder.add_node("answer", lambda state: state)
    builder.add_edge(START, "answer")
    builder.add_edge("answer", END)
    graph = builder.compile(checkpointer=EmptySaver())

    with pytest.raises(BridgeInputError, match="neither get_tuple\\(\\) nor aget_tuple"):
        LangGraphBridge(graph)
