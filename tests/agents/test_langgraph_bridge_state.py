"""LangGraph bridge state tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.agents.base import AgentTurnInput, BridgeInputError
from easycat.agents.langgraph import LangGraphBridge
from easycat.journal import InMemoryRingBuffer
from tests.agents._recorder_support import make_recorder
from tests.agents._stream_events import stream_event

from ._langgraph_bridge_support import (
    _MockAIMessageChunk,
    _MockCompiledGraph,
    _MockMessage,
    _MockState,
    _model_stream,
    _node_end,
    _node_start,
)


class TestLangGraphBridgeState:
    async def test_snapshot_includes_checkpoint_id(self):
        graph = _MockCompiledGraph(state=_MockState(checkpoint_id="cp-snap"))
        bridge = LangGraphBridge(graph)
        async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            pass
        snap = bridge.snapshot_state()
        assert snap.fields["framework"] == "langgraph"
        assert snap.fields["checkpoint_id"] == "cp-snap"
        assert snap.fields["thread_id"] == bridge._thread_id

    async def test_apply_interruption_rewrites_last_ai_via_update_state(self):
        ai_msg = _MockMessage("assistant", "the full reply", message_id="m-ai-1")
        state = _MockState(values={"messages": [_MockMessage("user", "hi"), ai_msg]})
        graph = _MockCompiledGraph(state=state)
        bridge = LangGraphBridge(graph)

        bridge.apply_interruption("the full")
        await bridge.aclose()  # Writes the staged change.
        assert graph.update_state_calls
        _cfg, values = graph.update_state_calls[0]
        assert "messages" in values
        # Last AI message in state now truncated.
        assert state.values["messages"][-1].content == "the full..."

    async def test_apply_interruption_no_ai_message_is_noop(self):
        state = _MockState(values={"messages": [_MockMessage("user", "hi")]})
        graph = _MockCompiledGraph(state=state)
        bridge = LangGraphBridge(graph)
        bridge.apply_interruption("something")
        await bridge.aclose()  # Writes the staged change.
        assert not graph.update_state_calls

    def test_reset_rotates_thread_id(self):
        graph = _MockCompiledGraph(state=_MockState())
        bridge = LangGraphBridge(graph, thread_id="original")
        assert bridge._thread_id == "original"
        bridge.reset()
        assert bridge._thread_id != "original"

    async def test_interruption_note(self):
        graph = _MockCompiledGraph(state=_MockState(values={"messages": []}))
        bridge = LangGraphBridge(graph)
        bridge.apply_interruption("", note="user interrupted")
        await bridge.aclose()  # Writes the staged change.
        assert graph.update_state_calls

    async def test_get_stream_writer_custom_event_yields_text_delta(self):
        """``get_stream_writer`` writes land as ``("custom", payload)``
        tuples on the top-level graph's ``on_chain_stream``.  Payloads
        with a ``text`` field should drive TTS; opaque telemetry and
        bare debug/progress strings should stay silent."""
        graph_chunk_text = stream_event(
            "chain_stream",
            "LangGraph",
            "g1",
            metadata={},
            chunk=("custom", {"text": "Looking that up..."}),
        )
        graph_chunk_telemetry = stream_event(
            "chain_stream", "LangGraph", "g1", metadata={}, chunk=("custom", {"progress": 0.5})
        )
        graph_chunk_plain_string = stream_event(
            "chain_stream", "LangGraph", "g1", metadata={}, chunk=("custom", "plain status")
        )
        scripted = [
            _node_start("planner", "n1"),
            graph_chunk_text,
            graph_chunk_telemetry,
            graph_chunk_plain_string,
            _node_end("planner", "n1"),
        ]
        graph = _MockCompiledGraph(scripted)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("x"), make_recorder()):
            events.append(ev)

        text_deltas = [e.text for e in events if e.kind == "text_delta"]
        assert text_deltas == ["Looking that up..."]

    async def test_interrupt_via_updates_channel_raises(self):
        """``interrupt()`` lands as ``("updates", {"__interrupt__": (...)})``
        on the top-level graph's ``on_chain_stream`` when
        ``stream_mode=["updates"]`` is passed to ``astream_events``.
        Voice runtimes cannot resume HITL, so the bridge fails loudly."""

        class _MockInterrupt:
            def __init__(self, value: Any) -> None:
                self.value = value
                self.id = "irq-1"

        graph_chunk = stream_event(
            "chain_stream",
            "LangGraph",
            "g1",
            metadata={},
            chunk=(
                "updates",
                {"__interrupt__": (_MockInterrupt("approve?"),)},
            ),
        )
        scripted = [_node_start("planner", "n1"), graph_chunk]
        graph = _MockCompiledGraph(scripted)
        bridge = LangGraphBridge(graph)

        with pytest.raises(BridgeInputError, match="interrupt"):
            async for _ in bridge.invoke(AgentTurnInput.from_text("x"), make_recorder()):
                pass

    async def test_post_stream_pending_interrupt_raises(self):
        """If a graph stops with pending interrupts but the ``updates``
        channel didn't surface them (older LangGraph, custom checkpointer),
        the post-stream ``state.tasks[i].interrupts`` sweep should still
        flag the HITL mismatch."""

        class _Interrupt:
            def __init__(self, value: Any) -> None:
                self.value = value

        class _Task:
            def __init__(self, interrupts: tuple[Any, ...]) -> None:
                self.interrupts = interrupts

        state = _MockState(values={"messages": []}, checkpoint_id="cp-paused")
        state.tasks = (_Task((_Interrupt("review?"),)),)
        graph = _MockCompiledGraph([_node_start("p", "n1"), _node_end("p", "n1")], state=state)
        bridge = LangGraphBridge(graph)

        with pytest.raises(BridgeInputError, match="interrupt"):
            async for _ in bridge.invoke(AgentTurnInput.from_text("x"), make_recorder()):
                pass

    async def test_custom_messages_key_surfaces_final_output(self):
        """When the graph's state schema uses a non-default messages key,
        the end-of-turn ``done.structured_output`` must still be the last
        message in that key rather than silently dropping to ``None``."""
        ai_msg = _MockMessage("assistant", "final reply", message_id="m-1")
        state = _MockState(
            values={"chat_history": [_MockMessage("user", "hi"), ai_msg]},
            checkpoint_id="cp-final",
        )
        scripted = [
            _node_start("chat", "n1"),
            _model_stream("final reply", run_id="m1", parent="n1", node="chat"),
            _node_end("chat", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph, messages_key="chat_history")

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        done = [e for e in events if e.kind == "done"]
        assert done and done[0].structured_output is ai_msg

    async def test_non_streaming_node_text_falls_back_to_final_message(self):
        """A node that streams nothing is heard through the final message of the graph."""
        ai_msg = _MockMessage("assistant", "the actual reply", message_id="m-1")
        state = _MockState(
            values={"messages": [_MockMessage("user", "hi"), ai_msg]},
            checkpoint_id="cp-final",
        )
        scripted = [
            _node_start("answer", "n1"),
            _node_end("answer", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        text_deltas = [e for e in events if e.kind == "text_delta"]
        done = [e for e in events if e.kind == "done"]
        assert text_deltas == []  # node did not stream
        assert done and done[0].text == "the actual reply"
        assert done[0].structured_output is ai_msg

    async def test_nested_lcel_node_intermediate_not_spoken(self):
        """A node that is a chain streams each of its steps, and then its result.

        Only the stream of the node itself is spoken. The run the graph started first is the
        graph, not the node, so a node must not be taken for a step of it."""
        scripted = [
            stream_event("chain_start", "LangGraph", "graph", metadata={}),
            stream_event(
                "chain_start",
                "answer",
                "n1",
                "graph",
                metadata={"langgraph_node": "answer", "langgraph_step": 1},
            ),
            stream_event(
                "chain_start", "f", "c1", "graph", "n1", metadata={"langgraph_node": "answer"}
            ),
            stream_event(
                "chain_stream",
                "f",
                "c1",
                "graph",
                "n1",
                metadata={"langgraph_node": "answer"},
                chunk="INTERMEDIATE",
            ),
            stream_event(
                "chain_stream",
                "answer",
                "n1",
                "graph",
                metadata={"langgraph_node": "answer"},
                chunk="the real answer",
            ),
            stream_event(
                "chain_end", "answer", "n1", "graph", metadata={"langgraph_node": "answer"}
            ),
        ]
        graph = _MockCompiledGraph(scripted)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("x"), make_recorder()):
            events.append(ev)

        text_deltas = [e.text for e in events if e.kind == "text_delta"]
        assert text_deltas == ["the real answer"]

    async def test_transformed_final_message_overrides_streamed_model_text(self):
        """The final message of the graph is the answer, even if a node changed the model's words.

        The caller has already heard those: what was streamed cannot be unsaid.
        """
        final_msg = _MockMessage("assistant", "Final: Hello world", message_id="m-1")
        state = _MockState(
            values={"messages": [_MockMessage("user", "hi"), final_msg]},
            checkpoint_id="cp-final",
        )
        scripted = [
            _node_start("answer", "n1"),
            _model_stream("Hello ", run_id="m1", parent="n1", node="answer"),
            _model_stream("world", run_id="m1", parent="n1", node="answer"),
            _node_end("answer", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        # The raw model tokens streamed live and were already spoken;
        # the transformed final message is NOT re-emitted as a delta
        # (that would double-speak).
        text_deltas = [e.text for e in events if e.kind == "text_delta"]
        assert text_deltas == ["Hello ", "world"]
        done = [e for e in events if e.kind == "done"]
        assert done and done[0].text == "Final: Hello world"
        assert done[0].structured_output is final_msg

    async def test_done_text_is_empty_when_tail_is_not_ai_message(self):
        """A graph that adds no reply says nothing. The last message is the caller's own."""
        user_msg = _MockMessage("user", "what time is it?")
        state = _MockState(values={"messages": [user_msg]}, checkpoint_id="cp-final")
        scripted = [
            _node_start("router", "n1"),
            _node_end("router", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(
            AgentTurnInput.from_text("what time is it?"), make_recorder()
        ):
            events.append(ev)

        text_deltas = [e for e in events if e.kind == "text_delta"]
        done = [e for e in events if e.kind == "done"]
        assert text_deltas == []
        assert done and done[0].text == ""
        # structured_output still reflects the (non-AI) tail so callers
        # introspecting the raw graph state aren't surprised.
        assert done[0].structured_output is user_msg

    async def test_custom_chunk_then_final_ai_message_both_spoken(self):
        """A progress note does not stand in for the answer that comes after it."""
        ai_msg = _MockMessage("assistant", "Here is the answer.", message_id="m-1")
        state = _MockState(
            values={"messages": [_MockMessage("user", "hi"), ai_msg]},
            checkpoint_id="cp-final",
        )
        custom_chunk = stream_event(
            "chain_stream",
            "LangGraph",
            "g1",
            metadata={},
            chunk=("custom", {"text": "Looking that up... "}),
        )
        scripted = [
            _node_start("plan", "n1"),
            custom_chunk,
            _node_end("plan", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        text_deltas = [e.text for e in events if e.kind == "text_delta"]
        done = [e for e in events if e.kind == "done"]
        assert text_deltas == ["Looking that up... ", "Here is the answer."]
        assert done and done[0].text == "Looking that up... Here is the answer."
        assert done[0].structured_output is ai_msg

    async def test_default_include_types_surface_non_chat_llm(self):
        """A model that is no chat model is heard without any setting.

        It only sends ``on_llm_*`` events, and the node around it streams a dict that says nothing.
        The test needs ``on_llm_start``: without it the bridge would not weigh dropping the tokens.
        A narrower ``include_types`` would lose the custom events, which LangChain types by name.
        """

        class _GenerationChunk:
            def __init__(self, text: str) -> None:
                self.text = text

        captured: dict[str, Any] = {}

        class _CapturingGraph(_MockCompiledGraph):
            def astream_events(self, input: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
                captured["kwargs"] = kwargs
                return super().astream_events(input, **kwargs)

        scripted = [
            _node_start("answer", "n1"),
            stream_event(
                "llm_start",
                "OpenAI",
                "l1",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "llm_stream",
                "OpenAI",
                "l1",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                chunk=_GenerationChunk("completion text"),
            ),
            _node_end("answer", "n1"),
        ]
        graph = _CapturingGraph(scripted)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        assert "include_types" not in captured["kwargs"]
        text = "".join(e.text for e in events if e.kind == "text_delta")
        assert text == "completion text"
        done = [e for e in events if e.kind == "done"]
        assert done and done[0].text == "completion text"

    async def test_node_direct_non_chat_llm_to_plain_state_field_is_audible(self):
        """A model that is no chat model is heard when its text ends in a field of the state.

        Its tokens are the only text there is: the last message of the graph is still the user's.
        """

        class _GenerationChunk:
            def __init__(self, text: str) -> None:
                self.text = text

        user_msg = _MockMessage("user", "hi")
        # Output landed in a plain "draft" field, not "messages" — the
        # messages tail stays the user turn so ``_last_output`` is not an
        # AI message and ``done.text`` falls back to the streamed text.
        state = _MockState(
            values={"messages": [user_msg], "draft": "completion text"},
            checkpoint_id="cp-final",
        )
        scripted = [
            _node_start("answer", "n1"),
            stream_event(
                "llm_start",
                "OpenAI",
                "l1",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "llm_stream",
                "OpenAI",
                "l1",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                chunk=_GenerationChunk("completion text"),
            ),
            # The node's composed state output — a dict that
            # ``_dict_output_text`` filters out (no conventional key).
            stream_event(
                "chain_stream",
                "answer",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                chunk={"draft": "completion text"},
            ),
            _node_end("answer", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        text = "".join(e.text for e in events if e.kind == "text_delta")
        done = [e for e in events if e.kind == "done"]
        assert text == "completion text"
        assert done and done[0].text == "completion text"

    async def test_nested_lcel_llm_under_node_uses_redacted_node_stream(self):
        """A model in a chain inside a node is not heard: the chain decides what is said.

        The node is among the ancestors of the model here, but it is not its parent.
        """

        class _GenerationChunk:
            def __init__(self, text: str) -> None:
                self.text = text

        ai_msg = _MockMessage("assistant", "[REDACTED]", message_id="m-1")
        state = _MockState(
            values={"messages": [_MockMessage("user", "hi"), ai_msg]},
            checkpoint_id="cp-final",
        )
        scripted = [
            _node_start("answer", "n1"),
            stream_event(
                "chain_start",
                "RunnableSequence",
                "seq",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "llm_start",
                "FakeStreamingListLLM",
                "l1",
                "n1",
                "seq",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "llm_stream",
                "FakeStreamingListLLM",
                "l1",
                "n1",
                "seq",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                chunk=_GenerationChunk("SECRET_TOKEN=abc123"),
            ),
            stream_event(
                "chain_stream",
                "answer",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                chunk={"output": "[REDACTED]"},
            ),
            _node_end("answer", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        text = "".join(e.text for e in events if e.kind == "text_delta")
        done = [e for e in events if e.kind == "done"]
        assert text == "[REDACTED]"
        assert "SECRET_TOKEN" not in text
        assert done and done[0].text == "[REDACTED]"

    async def test_suppressed_parented_llm_without_public_output_stays_silent(self):
        """The raw output of a model inside a chain is not spoken when the chain says nothing.

        A later step of the chain may have redacted or dropped it on purpose.
        """

        user_msg = _MockMessage("user", "hi")
        state = _MockState(
            values={"messages": [user_msg], "internal": "dropped"},
            checkpoint_id="cp-final",
        )
        scripted = [
            _node_start("answer", "n1"),
            stream_event(
                "chain_start",
                "RunnableSequence",
                "seq",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "llm_start",
                "OpenAI",
                "l1",
                "n1",
                "seq",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "llm_end",
                "OpenAI",
                "l1",
                "n1",
                "seq",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                output={"generations": [[{"text": "SECRET_TOKEN=abc123"}]]},
            ),
            # The node's composed state output is intentionally not
            # speakable (no conventional public text key).
            stream_event(
                "chain_stream",
                "answer",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                chunk={"internal": "dropped"},
            ),
            _node_end("answer", "n1"),
        ]
        graph = _MockCompiledGraph(scripted, state=state)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        text = "".join(e.text for e in events if e.kind == "text_delta")
        done = [e for e in events if e.kind == "done"]
        assert text == ""
        assert done and done[0].text == ""
        assert all("SECRET_TOKEN" not in (e.text or "") for e in events)

    async def test_dispatch_custom_event_drives_text_delta_by_default(self):
        """A custom event is spoken. LangChain filters it by name, so any filter would drop it."""

        captured: dict[str, Any] = {}

        class _CapturingGraph(_MockCompiledGraph):
            def astream_events(self, input: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
                captured["kwargs"] = kwargs
                return super().astream_events(input, **kwargs)

        scripted = [
            _node_start("answer", "n1"),
            stream_event(
                "custom_event",
                "status",
                "c1",
                "n1",
                metadata={"langgraph_node": "answer", "checkpoint_id": "cp-1"},
                text="thinking...",
            ),
            _node_end("answer", "n1"),
        ]
        graph = _CapturingGraph(scripted)
        bridge = LangGraphBridge(graph)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
            events.append(ev)

        # The bridge must not silently re-add a filter that would strip
        # the event upstream before the translator sees it.
        assert "include_types" not in captured["kwargs"]
        text_events = [e for e in events if e.kind == "text_delta"]
        assert text_events and text_events[0].text == "thinking..."

    async def test_parallel_siblings_parented_to_agent_not_each_other(self):
        """Two nodes that run at once are both children of the agent, and a model that of its node.

        The parents come from the events, because the last unit opened may be the other node.
        """
        scripted = [
            _node_start("research", "n-a"),  # parent_ids=[]
            _node_start("write", "n-b"),  # parent_ids=[] (sibling, still open)
            stream_event(
                "chat_model_start",
                "ChatOpenAI",
                "m-b",
                "n-b",
                metadata={"langgraph_node": "write", "checkpoint_id": "cp-1"},
            ),
            stream_event(
                "chat_model_end",
                "ChatOpenAI",
                "m-b",
                "n-b",
                metadata={"langgraph_node": "write", "checkpoint_id": "cp-1"},
                output=_MockAIMessageChunk(content="W"),
            ),
            _node_end("write", "n-b"),
            _node_end("research", "n-a"),
        ]
        graph = _MockCompiledGraph(scripted)
        bridge = LangGraphBridge(graph)

        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)
        async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), rec):
            pass

        entered = {
            r.data["display_name"]: r.data for r in journal.read() if r.name == "unit_entered"
        }
        agent_id = entered[bridge._display_name]["unit_id"]
        # Both siblings hang off the agent — not off each other.
        assert entered["research"]["parent_unit_id"] == agent_id
        assert entered["write"]["parent_unit_id"] == agent_id
        # The model started while both siblings were open is parented to
        # the sibling its parent_ids points at (write = node-n-b).
        assert entered["ChatOpenAI"]["parent_unit_id"] == "node-n-b"
