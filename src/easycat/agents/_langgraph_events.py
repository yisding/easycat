"""What LangGraph's stream says about the graph itself: its nodes, writers and pauses.

The text and the tool calls inside a node are LangChain events, which
:mod:`easycat.agents._langchain_events` translates for both bridges.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from typing import Any
from uuid import uuid4

from easycat.agents._langchain_events import _custom_event_text, close_top_ended_cursors
from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    BridgeInputError,
    ExecutionCursor,
    UnitKind,
)

_GRAPH_STREAM_MODES = frozenset({"values", "updates", "messages", "custom", "debug"})


def graph_stream_chunk(event: dict[str, Any]) -> tuple[str, Any] | None:
    """Return the ``(mode_name, payload)`` of a chunk that the graph itself sent.

    A node sends ``on_chain_stream`` events too, but its chunks are no such tuples.
    """
    if event.get("event") != "on_chain_stream":
        return None
    data = event.get("data")
    chunk = data.get("chunk") if isinstance(data, dict) else None
    if not isinstance(chunk, tuple) or len(chunk) != 2:
        return None
    mode_name, payload = chunk
    if not isinstance(mode_name, str) or mode_name not in _GRAPH_STREAM_MODES:
        return None
    return mode_name, payload


def graph_chunk_events(mode_name: str, payload: Any) -> Iterator[AgentBridgeEvent]:
    """Speak what a node wrote with ``get_stream_writer()``, and refuse a paused graph.

    Only a payload with a ``text``, ``speak`` or ``say`` key is spoken. Others are
    progress data for a user interface.
    """
    if mode_name == "custom":
        text = _custom_event_text(payload)
        if text:
            yield AgentBridgeEvent(kind="text_delta", text=text)
    elif mode_name == "updates" and isinstance(payload, dict) and payload.get("__interrupt__"):
        raise paused_graph_error(payload["__interrupt__"])


def paused_graph_error(interrupts: Iterable[Any]) -> BridgeInputError:
    try:
        previews = [repr(getattr(item, "value", item))[:120] for item in interrupts]
    except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
        previews = [repr(interrupts)[:200]]
    return BridgeInputError(
        "LangGraph graph paused on interrupt() — voice runtimes cannot "
        "resume human-in-the-loop graphs (no UI to collect the human "
        "response).  Rework the graph to avoid interrupt() / "
        "Command(resume=...) when running through LangGraphBridge, or "
        "construct your own bridge that drives astream(stream_mode=[...]) "
        "and surfaces interrupts to your application layer.  "
        f"Pending interrupts: {previews}"
    )


def track_open_units(
    event: dict[str, Any],
    recorder: AgentRecorder,
    agent_cursor: ExecutionCursor,
    open_cursors: dict[str, ExecutionCursor],
    last_node_by_ns: dict[tuple[str, ...], tuple[str, Any]],
    ended_runs: set[str],
) -> None:
    """Record the start and end of each node and model call, and the move to a new node.

    ``open_cursors`` is keyed by ``run_id``. A run that ends while a parallel one is
    open above it waits in ``ended_runs``.
    """
    event_type = event.get("event")
    run_id = str(event.get("run_id") or "")
    if event_type in ("on_chain_end", "on_chat_model_end", "on_llm_end"):
        if run_id in open_cursors:
            ended_runs.add(run_id)
            close_top_ended_cursors(recorder, open_cursors, ended_runs)
        return

    run_id = run_id or uuid4().hex[:8]
    if run_id in open_cursors:
        return
    name = event.get("name")
    if event_type == "on_chain_start":
        metadata = event.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        # The other chains that start in a node have its name in the metadata only.
        if not name or name != metadata.get("langgraph_node") or name in ("__start__", "__end__"):
            return
        _record_handoff(name, metadata, recorder, last_node_by_ns)
        unit_id, unit_kind = f"node-{run_id}", UnitKind.WORKFLOW_NODE
    elif event_type in ("on_chat_model_start", "on_llm_start"):
        unit_id, unit_kind = f"model-{run_id}", UnitKind.MODEL_NODE
    else:
        return
    cursor = ExecutionCursor(
        unit_id=unit_id,
        unit_kind=unit_kind,
        display_name=str(name or "model"),
        parent_unit_id=_parent_unit_id(event.get("parent_ids") or (), open_cursors, agent_cursor),
        committable=False,
    )
    recorder.record_unit_entered(cursor)
    open_cursors[run_id] = cursor


def _record_handoff(
    node: str,
    metadata: dict[str, Any],
    recorder: AgentRecorder,
    last_node_by_ns: dict[tuple[str, ...], tuple[str, Any]],
) -> None:
    # The namespace is ``<node>:<run>|<node>:<run>``. Its last part is this node, so the
    # nodes of one subgraph have the rest in common.
    namespace = tuple((metadata.get("langgraph_checkpoint_ns") or "").split("|"))[:-1]
    step = metadata.get("langgraph_step")
    previous = last_node_by_ns.get(namespace)
    last_node_by_ns[namespace] = (node, step)
    if previous is None:
        return
    previous_node, previous_step = previous
    # Nodes of the same step run in parallel. There is no edge between them.
    if previous_node != node and (step is None or previous_step != step):
        recorder.record_framework_handoff(
            from_unit=previous_node, to_unit=node, reason="langgraph_edge"
        )


def _parent_unit_id(
    parent_ids: Sequence[Any],
    open_cursors: dict[str, ExecutionCursor],
    agent_cursor: ExecutionCursor,
) -> str:
    """Return the nearest open unit around a run, given its ancestors from the root on.

    The unit that opened last is no substitute: with parallel nodes, it can be another.
    """
    for parent_id in reversed(parent_ids):
        cursor = open_cursors.get(str(parent_id))
        if cursor is not None:
            return cursor.unit_id
    return agent_cursor.unit_id
