"""Translate the events of ``astream_events(version="v2")`` for a turn.

The LangChain and the LangGraph bridge share this, since a compiled graph is a
``Runnable`` too. LangChain reports the same text and the same tool call several
times: the model streams it, and so does every chain around the model.
:class:`StreamState` remembers what has been reported.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from easycat.agents._langchain_messages import message_text
from easycat.agents.base import (
    NULL_RECORDER,
    AgentBridgeEvent,
    AgentRecorder,
    ExecutionCursor,
)
from easycat.cancel import CancelToken

logger = logging.getLogger(__name__)


@dataclass
class StreamState:
    """What the events of a turn said so far. The keys are LangChain ``run_id``s."""

    # Every step of a chain streams its own output, so only the outermost run speaks.
    # LangGraph runs its nodes as steps of the graph, but each of them speaks too.
    root_run: str | None = None
    node_runs: set[str] = field(default_factory=set)
    # A chain around a chat model repeats the text that the model streams.
    chains_over_chat_models: set[str] = field(default_factory=set)
    # A completion model (``BaseLLM``) in a chain does not speak. The chain does: a
    # later step may have removed something from the model's text.
    llms_in_chains: set[str] = field(default_factory=set)
    # Models that streamed text. The event for their end has all of it once more.
    streamed_runs: set[str] = field(default_factory=set)

    # The id and the name of a tool call, which only its first chunk has.
    calls_by_chunk: dict[tuple[str, Any], tuple[str, str]] = field(default_factory=dict)
    # Calls that the model's chunks have announced, by tool name and in order. The tool's
    # own events have a ``run_id`` instead of the call id.
    announced_calls: defaultdict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    call_id_by_run: dict[str, str] = field(default_factory=dict)

    unfinished_calls: Counter[str] = field(default_factory=Counter)
    cancelled: bool = False

    def should_stop(self, cancel_token: CancelToken | None, recorder: AgentRecorder) -> bool:
        """Record a cancel once, and return whether the stream can end.

        It cannot while a tool runs: a started tool still owes its result.
        """
        if cancel_token is None or not cancel_token.is_cancelled:
            return False
        if not self.cancelled:
            self.cancelled = True
            recorder.record_cancellation_boundary(reason="cancel_token_set")
        return not self.unfinished_calls

    def pass_on(self, events: Iterable[AgentBridgeEvent]) -> tuple[list[AgentBridgeEvent], bool]:
        """Return the events to yield, and whether the turn ends with them.

        After a cancel, that is only the rest of the tool calls that had started.
        """
        passed: list[AgentBridgeEvent] = []
        for event in events:
            call_id = event.call_id or ""
            is_rest_of_call = event.kind in ("tool_delta", "tool_result")
            if self.cancelled and not (is_rest_of_call and self.unfinished_calls[call_id]):
                continue
            passed.append(event)
            if event.kind == "tool_started":
                self.unfinished_calls[call_id] += 1
            elif event.kind == "tool_result":
                self.unfinished_calls -= Counter([call_id])
        return passed, self.cancelled and not self.unfinished_calls


def stream_event_object(event: Any, framework: str) -> dict[str, Any] | None:
    """Return the event, or ``None`` for one that would break the code that reads it."""
    problem = _event_problem(event)
    if problem is None:
        return event
    logger.warning("Ignoring malformed %s stream event: %s", framework, problem)
    return None


def _event_problem(event: Any) -> str | None:
    if not isinstance(event, dict):
        return "expected an object"
    parent_ids = event.get("parent_ids")
    if parent_ids is not None and (
        not isinstance(parent_ids, Sequence) or isinstance(parent_ids, (str, bytes, bytearray))
    ):
        return "parent_ids must be an array"
    metadata = event.get("metadata")
    checkpoint_ns = metadata.get("langgraph_checkpoint_ns") if isinstance(metadata, dict) else None
    if checkpoint_ns is not None and not isinstance(checkpoint_ns, str):
        return "langgraph_checkpoint_ns must be a string"
    return None


@dataclass(frozen=True, slots=True)
class _Event:
    raw: dict[str, Any]
    recorder: AgentRecorder
    state: StreamState

    @property
    def run_id(self) -> str:
        return self.raw.get("run_id") or ""

    @property
    def name(self) -> str:
        return self.raw.get("name") or ""

    @property
    def parent_ids(self) -> list[str]:
        """The runs around this one, from the outermost to the nearest."""
        return [str(parent_id) for parent_id in self.raw.get("parent_ids") or ()]

    def data(self, key: str) -> Any:
        data = self.raw.get("data")
        return data.get(key) if isinstance(data, dict) else None


def translate_stream_event(
    event: dict[str, Any],
    recorder: AgentRecorder = NULL_RECORDER,
    state: StreamState | None = None,
) -> Iterator[AgentBridgeEvent]:
    """Yield the text and the tool calls of one event, and record the tool calls."""
    handler = _EVENT_HANDLERS.get(event.get("event") or "")
    if handler is not None:
        yield from handler(_Event(event, recorder, state or StreamState())) or ()


def close_top_ended_cursors(
    recorder: AgentRecorder,
    open_cursors: dict[str, ExecutionCursor],
    ended_runs: set[str],
) -> None:
    """Close the ended units on top of the stack.

    The recorder closes units in the reverse order only. So a run that ends while a
    parallel one is open above it waits in ``ended_runs`` until that one ends.
    """
    while open_cursors:
        last_run_id = next(reversed(open_cursors))
        if last_run_id not in ended_runs:
            break
        cursor = open_cursors.pop(last_run_id)
        ended_runs.discard(last_run_id)
        recorder.record_unit_exited(cursor.as_committable(), reason=None)


# ── One handler for each type of event ────────────────────────────


def _on_chain_start(event: _Event) -> None:
    if not event.run_id:
        return
    if event.state.root_run is None and not event.parent_ids:
        event.state.root_run = event.run_id
    metadata = event.raw.get("metadata")
    node = metadata.get("langgraph_node") if isinstance(metadata, dict) else None
    # Every run in a node has the node in its metadata. Its own run also has its name.
    if node and event.name == node:
        event.state.node_runs.add(event.run_id)


def _on_chat_model_start(event: _Event) -> None:
    event.state.chains_over_chat_models.update(event.parent_ids)


def _on_llm_start(event: _Event) -> None:
    # A model that a node calls directly speaks: the output of the node is a dict of
    # state, which is not spoken. Only the nearest parent counts, since a chain in the
    # node has the node among its parents too.
    if event.run_id and event.parent_ids and event.parent_ids[-1] not in event.state.node_runs:
        event.state.llms_in_chains.add(event.run_id)


def _on_chain_stream(event: _Event) -> Iterator[AgentBridgeEvent]:
    state = event.state
    if not state.chains_over_chat_models.isdisjoint([event.run_id, *event.parent_ids]):
        return
    is_step = state.root_run is not None and event.run_id != state.root_run
    if event.run_id and is_step and event.run_id not in state.node_runs:
        return
    yield from _text(_plain_chunk_text(event.data("chunk")))


def _on_chat_model_stream(event: _Event) -> Iterator[AgentBridgeEvent]:
    chunk = event.data("chunk")
    if chunk is None:
        return
    yield from _streamed_text(event, message_text(chunk))
    for call_chunk in getattr(chunk, "tool_call_chunks", None) or []:
        if isinstance(call_chunk, dict):
            yield from _on_tool_call_chunk(event, call_chunk)


def _on_llm_stream(event: _Event) -> Iterator[AgentBridgeEvent]:
    if event.run_id not in event.state.llms_in_chains:
        yield from _streamed_text(event, _generation_chunk_text(event.data("chunk")))


def _streamed_text(event: _Event, text: str) -> Iterator[AgentBridgeEvent]:
    # A model can stream chunks without text and give the text at its end.
    if text:
        event.state.streamed_runs.add(event.run_id)
    yield from _text(text)


def _on_chat_model_end(event: _Event) -> Iterator[AgentBridgeEvent]:
    output = event.data("output")
    if output is not None and not _has_streamed(event):
        yield from _text(message_text(output))


def _on_llm_end(event: _Event) -> Iterator[AgentBridgeEvent]:
    if event.run_id not in event.state.llms_in_chains and not _has_streamed(event):
        yield from _text(_llm_result_text(event.data("output")))


def _has_streamed(event: _Event) -> bool:
    return bool(event.run_id) and event.run_id in event.state.streamed_runs


def _on_custom_event(event: _Event) -> Iterator[AgentBridgeEvent]:
    yield from _text(_custom_event_text(event.raw.get("data")))


def _text(text: str) -> Iterator[AgentBridgeEvent]:
    if text:
        yield AgentBridgeEvent(kind="text_delta", text=text)


def _on_tool_call_chunk(event: _Event, chunk: dict[str, Any]) -> Iterator[AgentBridgeEvent]:
    """Report a tool call while the model still writes its arguments."""
    name, call_id = chunk.get("name") or "", chunk.get("id") or ""
    is_start = bool(name)
    if chunk.get("index") is not None:
        key = (event.run_id, chunk["index"])
        known_id, known_name = event.state.calls_by_chunk.get(key, ("", ""))
        call_id, name = call_id or known_id, name or known_name
        event.state.calls_by_chunk[key] = (call_id, name)
    if is_start:
        if call_id:
            event.state.announced_calls[name].append(call_id)
        event.recorder.record_tool_call(phase="start", name=name, call_id=call_id or None)
        yield AgentBridgeEvent(kind="tool_started", tool_name=name, call_id=call_id)
    arguments = chunk.get("args")
    if arguments:
        event.recorder.record_tool_call(phase="delta", name=name, call_id=call_id or None)
        yield AgentBridgeEvent(kind="tool_delta", tool_name=name, call_id=call_id, text=arguments)


def _on_tool_start(event: _Event) -> Iterator[AgentBridgeEvent]:
    announced = event.state.announced_calls[event.name]
    if announced:
        event.state.call_id_by_run[event.run_id] = announced.pop(0)
        return
    event.recorder.record_tool_call(phase="start", name=event.name, call_id=event.run_id or None)
    yield AgentBridgeEvent(
        kind="tool_started",
        tool_name=event.name,
        call_id=event.run_id,
        text=_tool_args_preview(event.data("input")),
    )


def _on_tool_end(event: _Event) -> Iterator[AgentBridgeEvent]:
    call_id = event.state.call_id_by_run.pop(event.run_id, event.run_id)
    event.recorder.record_tool_call(phase="result", name=event.name, call_id=call_id or None)
    yield AgentBridgeEvent(
        kind="tool_result",
        tool_name=event.name,
        call_id=call_id,
        result=_tool_result_text(event.data("output")),
    )


def _on_tool_error(event: _Event) -> Iterator[AgentBridgeEvent]:
    call_id = event.state.call_id_by_run.pop(event.run_id, event.run_id)
    event.recorder.record_tool_call(phase="error", name=event.name, call_id=call_id or None)
    yield AgentBridgeEvent(
        kind="tool_result", tool_name=event.name, call_id=call_id, reason="tool_error"
    )


_EVENT_HANDLERS: dict[str, Callable[[_Event], Iterator[AgentBridgeEvent] | None]] = {
    "on_chain_start": _on_chain_start,
    "on_chat_model_start": _on_chat_model_start,
    "on_llm_start": _on_llm_start,
    "on_chain_stream": _on_chain_stream,
    "on_chat_model_stream": _on_chat_model_stream,
    "on_llm_stream": _on_llm_stream,
    "on_chat_model_end": _on_chat_model_end,
    "on_llm_end": _on_llm_end,
    "on_custom_event": _on_custom_event,
    "on_tool_start": _on_tool_start,
    "on_tool_end": _on_tool_end,
    "on_tool_error": _on_tool_error,
}


# ── The text in what the events carry ─────────────────────────────


def _custom_event_text(payload: Any) -> str:
    """Return the text of a custom event that says it wants to be spoken.

    Others are progress data or debug output for a user interface.
    """
    if isinstance(payload, dict):
        for key in ("text", "speak", "say"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


# Where LangChain's own chains put their answer: ``AgentExecutor`` uses ``output``,
# ``LLMChain`` ``text``, ``ConversationChain`` ``response``, ``RetrievalQA`` ``result``.
_CHAIN_OUTPUT_KEYS = ("output", "text", "response", "answer", "result")


def _dict_output_text(payload: dict[Any, Any]) -> str:
    """Return the answer in the output of a chain, but nothing of a dict with other data."""
    for key in _CHAIN_OUTPUT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _plain_chunk_text(chunk: Any) -> str:
    """Return the text of a chunk from a chain, or ``""`` for data such as a graph's state."""
    if chunk is None:
        return ""
    if isinstance(chunk, str):
        return chunk
    if hasattr(chunk, "content"):
        return message_text(chunk)
    if isinstance(chunk, dict):
        return _dict_output_text(chunk)
    return ""


def _generation_chunk_text(chunk: Any) -> str:
    """Return the text of a ``GenerationChunk``, which has no ``content``."""
    if chunk is None:
        return ""
    if isinstance(chunk, str):
        return chunk
    text = getattr(chunk, "text", None)
    if isinstance(text, str):
        return text
    return ""


def _llm_result_text(output: Any) -> str:
    """Return the text of an ``LLMResult``, which can be an object or a dict."""
    if output is None:
        return ""
    if isinstance(output, dict):
        generations = output.get("generations")
    else:
        generations = getattr(output, "generations", None)
    if not isinstance(generations, list):
        return ""
    parts: list[str] = []
    for group in generations:
        if not isinstance(group, list):
            continue
        for gen in group:
            if isinstance(gen, dict):
                text = gen.get("text")
            else:
                text = getattr(gen, "text", None)
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def _tool_args_preview(args_input: Any) -> str:
    if isinstance(args_input, dict):
        try:
            return json.dumps(args_input, default=str)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return str(args_input)
    return "" if args_input is None else str(args_input)


def _tool_result_text(output: Any) -> str:
    if output is None:
        return ""
    if isinstance(getattr(output, "content", None), (str, list)):
        return message_text(output)
    return str(output)
