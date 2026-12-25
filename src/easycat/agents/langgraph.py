"""Run a compiled LangGraph graph as the agent of a call.

A graph is a LangChain ``Runnable``, so a turn is one ``astream_events(version="v2")``.
Two things need more than that:

- ``get_stream_writer()`` output and ``interrupt()`` are not events of their own. With
  ``stream_mode=["custom", "updates"]``, LangGraph puts both into ``on_chain_stream``
  events of the graph, as ``(mode_name, payload)``.
- The history lives in the checkpointer. To shorten a reply after a barge-in, the
  bridge sends the changed message again under its id, and the ``add_messages``
  reducer replaces it. The hooks that ask for this are synchronous, so they only stage
  the write. The next turn or ``aclose()`` makes it.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import logging
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import uuid4

from easycat._internal.concurrency import aclose_quietly
from easycat.agents._context import normalize_context_messages
from easycat.agents._helpers import merge_runnable_configs, truncated_reply
from easycat.agents._interruption import InterruptionJournal
from easycat.agents._langchain_events import (
    cancellation_drain_state,
    route_tool_cancellation_events,
    stream_event_object,
    translate_stream_event,
)
from easycat.agents._langchain_messages import (
    message_role,
    message_summary,
    message_text,
    replace_message_text,
)
from easycat.agents._langgraph_events import (
    graph_chunk_events,
    graph_stream_chunk,
    paused_graph_error,
    track_open_units,
)
from easycat.agents._state_serialization import serialize_framework_state
from easycat.agents.base import (
    NULL_RECORDER,
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    BridgeInputError,
    ExecutionCursor,
    FrameworkStateSnapshot,
    UnitKind,
)
from easycat.cancel import CancelToken
from easycat.journal.records import ErrorInfo

_DEFAULT_STREAM_MODES: tuple[str, ...] = ("custom", "updates")

logger = logging.getLogger(__name__)


@dataclass
class _LangGraphTurnAccumulator:
    """What :meth:`LangGraphBridge._drive_stream` learned, for the code that runs after it."""

    accumulated: str = ""
    # Text from ``get_stream_writer`` does not count. A graph can speak its progress and
    # then answer with a final message, which nothing has spoken yet.
    model_text_streamed: bool = False
    # The config that every state read after the stream uses.
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _PendingStateMutation:
    kind: str
    payload: Any
    config: dict[str, Any]
    interruption: InterruptionJournal | None = None


class LangGraphBridge:
    """Wraps a LangGraph ``CompiledStateGraph``.

    Parameters
    ----------
    graph:
        The compiled graph. It needs a checkpointer, which holds the history.
    thread_id:
        A thread to resume. By default the thread id bound with
        ``graph.with_config(configurable={"thread_id": ...})``, or a new one.
    messages_key:
        Where the graph's input takes the user's text, as a message. ``None``
        passes the text itself as the input.
    display_name:
        The name of the agent in the journal (by default the graph's class).
    include_types:
        A filter for ``astream_events``. LangChain compares it with the name of a
        custom event, so any filter also drops the text of
        ``dispatch_custom_event``. Use it only for a graph with very many events.
    """

    def __init__(
        self,
        graph: Any,
        *,
        thread_id: str | None = None,
        messages_key: str | None = "messages",
        display_name: str | None = None,
        include_types: Sequence[str] | None = None,
    ) -> None:
        if graph is None:
            raise BridgeInputError("LangGraphBridge requires a non-None graph=")
        if not hasattr(graph, "astream_events"):
            raise BridgeInputError(
                "LangGraphBridge requires a compiled LangGraph graph with "
                "astream_events() — got: " + type(graph).__name__
            )
        checkpointer = getattr(graph, "checkpointer", None)
        # ``compile(checkpointer=True)`` means "use the parent's", which a root graph does
        # not have, so its first turn would fail.
        if not checkpointer or checkpointer is True:
            raise BridgeInputError(
                "LangGraphBridge requires a graph compiled with a checkpointer. "
                "Call graph.compile(checkpointer=InMemorySaver()) (or another "
                "checkpointer) before passing it to LangGraphBridge."
            )
        try:
            from langgraph.checkpoint.base import BaseCheckpointSaver

            if isinstance(checkpointer, BaseCheckpointSaver):
                saver_type = type(checkpointer)
                has_sync = saver_type.get_tuple is not BaseCheckpointSaver.get_tuple
                has_async = saver_type.aget_tuple is not BaseCheckpointSaver.aget_tuple
                if not has_sync and not has_async:
                    raise BridgeInputError(
                        f"{saver_type.__name__} implements neither get_tuple() nor "
                        "aget_tuple(); use a functional sync or async LangGraph checkpointer."
                    )
        except ImportError:
            # A stand-in for a graph, without LangGraph installed.
            pass
        self._graph = graph
        bound = _bound_config(graph)
        resumed_thread_id = thread_id or _configurable(bound, "thread_id")
        self._thread_id = resumed_thread_id or str(uuid.uuid4())
        self._messages_key = messages_key
        self._display_name = display_name or type(graph).__name__
        self._include_types = list(include_types) if include_types is not None else None
        self._last_output: Any = None
        # The checkpoint that the last turn ended with, where the walk through the next
        # turn's checkpoints stops.
        self._last_checkpoint_id: str | None = None
        self._last_state_snapshot: Any = None
        self._pending_state_mutations: list[_PendingStateMutation] = []
        # A bound ``checkpoint_id`` means "run from this checkpoint". It is for the first
        # turn only: every later turn would fork from the same old state again.
        self._resume_checkpoint_id = _configurable(bound, "checkpoint_id")
        # A resumed thread may have a long history. The first turn finds out where it
        # ends, so as not to record all of it as checkpoints of its own.
        self._checkpoint_baseline_needs_seed = resumed_thread_id is not None
        # The messages with this turn's context, such as the caller's number. They are
        # deleted when the turn ends, or each turn would add another copy to the history.
        self._transient_context_ids: list[str] = []
        # The last turn was cancelled before its first token, so the last reply in the
        # history belongs to an earlier turn, which an interruption must not shorten.
        self._turn_produced_no_assistant = False

    # ── AgentBridge interface ─────────────────────────────

    def _config(self) -> dict[str, Any]:
        """Return the config for the latest checkpoint of this bridge's thread.

        ``astream_events`` uses it instead of the one bound to the graph, so it has to
        hold everything that was bound.
        """
        config = _bound_config(self._graph)
        configurable = dict(config.get("configurable") or {})
        configurable["thread_id"] = self._thread_id
        # Not left out: a ``RunnableBinding`` would add its bound id again.
        configurable["checkpoint_id"] = None
        config["configurable"] = configurable
        return config

    def _resume_config(self) -> dict[str, Any]:
        """:meth:`_config`, but from the bound checkpoint until the first turn has used it."""
        config = self._config()
        if self._resume_checkpoint_id is not None:
            config["configurable"]["checkpoint_id"] = self._resume_checkpoint_id
        return config

    def _messages_key_uses_add_messages(self) -> bool:
        """Whether the graph's messages use the ``add_messages`` reducer.

        Only that reducer replaces and deletes messages by id. In a channel without a
        reducer, ``update_state`` would replace the whole conversation, and another
        reducer, such as ``operator.add``, would append the markers to it. A channel
        that cannot be inspected counts as ``add_messages``.
        """
        key = self._messages_key or "messages"
        channels = getattr(self._graph, "channels", None)
        if not isinstance(channels, dict) or key not in channels:
            return True
        channel = channels[key]
        if type(channel).__name__ == "LastValue":
            return False
        operator = getattr(channel, "operator", None)
        if operator is None:
            return True
        return _is_add_messages_reducer(operator)

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        await self._seed_checkpoint_baseline(recorder)
        await self._flush_pending_state_mutations(recorder)

        agent_cursor = ExecutionCursor(
            unit_id=f"agent-{uuid4().hex[:8]}",
            unit_kind=UnitKind.AGENT,
            display_name=self._display_name,
            committable=False,
        )
        recorder.record_unit_entered(agent_cursor)

        # Clear what the last turn left. If this turn cannot read its final state, it must
        # not answer with the reply, or record the checkpoint, of the turn before.
        self._last_output = None
        self._last_state_snapshot = None
        self._turn_produced_no_assistant = False

        acc = _LangGraphTurnAccumulator()
        # The open cursors of the nodes and model calls, by LangChain ``run_id``.
        open_cursors: dict[str, ExecutionCursor] = {}
        # The last ``(node, step)`` in each subgraph, to notice a move from node to node.
        last_node_by_ns: dict[tuple[str, ...], tuple[str, Any]] = {}
        baseline_checkpoint_id = self._last_checkpoint_id

        drive = self._drive_stream(
            turn_input,
            recorder,
            agent_cursor,
            cancel_token,
            acc,
            open_cursors,
            last_node_by_ns,
        )
        try:
            async for bridge_event in drive:
                yield bridge_event
        finally:
            # A barge-in closes this generator, not the one it reads from. Close that one now:
            # its cleanup writes the partial reply, which ``apply_interruption()`` needs.
            await aclose_quietly(drive)

        for cursor in reversed(list(open_cursors.values())):
            recorder.record_unit_exited(cursor.as_committable(), reason=None)
        open_cursors.clear()
        # Before the checkpoints are recorded, so that the recorded state is without it.
        await self._purge_transient_context(recorder)

        # The history is only for the journal here, so a failing checkpointer does not
        # fail the turn. A pause that the stream did not report does.
        try:
            final_state = await self._get_state(acc.config)
            self._last_state_snapshot = final_state
            await self._record_checkpoint_trail(acc.config, baseline_checkpoint_id, recorder)
            self._last_checkpoint_id = _get_checkpoint_id(final_state)
            self._last_output = _messages_tail(final_state, self._messages_key or "messages")
            pending = _pending_interrupts(final_state)
            if pending:
                recorder.safe_exit_cursor(agent_cursor)
                raise paused_graph_error(pending)
        except BridgeInputError:
            await self._purge_transient_context(recorder)
            raise
        except Exception as exc:  # pragma: no cover — best-effort.
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            logger.warning("Failed to fetch final LangGraph state", exc_info=True)

        finalize = self._finalize_done(acc, agent_cursor, recorder)
        try:
            async for bridge_event in finalize:
                yield bridge_event
        finally:
            await aclose_quietly(finalize)

    async def _drive_stream(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        agent_cursor: ExecutionCursor,
        cancel_token: CancelToken | None,
        acc: _LangGraphTurnAccumulator,
        open_cursors: dict[str, ExecutionCursor],
        last_node_by_ns: dict[tuple[str, ...], tuple[str, Any]],
    ) -> AsyncIterator[AgentBridgeEvent]:
        """Stream the events of one turn, and clean up after a failure or a cancel.

        What the caller needs afterwards is in ``acc`` and ``open_cursors``.
        """
        # Runs that ended while a parallel one was open above them. The recorder closes
        # units in the reverse order only, so they wait for it.
        ended_runs: set[str] = set()
        # State of ``translate_stream_event``, to report each tool call and text once.
        tool_state: dict[str, Any] = {}
        cancelled = False

        async def commit_cancelled_turn() -> None:
            await self._commit_partial_assistant(acc.accumulated, recorder)
            if not acc.accumulated:
                self._turn_produced_no_assistant = True

        stream: AsyncIterator[dict[str, Any]] | None = None
        try:
            # A bound config of the wrong type fails here, inside the ``try``, so
            # that the agent's unit is closed as after any other failure.
            acc.config = self._config()
            input_payload = self._build_input(turn_input.text, turn_input.context)
            stream_config = self._resume_config()
            self._resume_checkpoint_id = None
            stream_kwargs: dict[str, Any] = {
                "version": "v2",
                "config": stream_config,
                "stream_mode": list(_DEFAULT_STREAM_MODES),
            }
            if self._include_types is not None:
                stream_kwargs["include_types"] = self._include_types

            stream = self._graph.astream_events(input_payload, **stream_kwargs)
            async for event in stream:
                requested = bool(cancel_token and cancel_token.is_cancelled)
                cancelled, stop_now = cancellation_drain_state(
                    requested=requested,
                    active=cancelled,
                    state=tool_state,
                    recorder=recorder,
                )
                if stop_now:
                    await commit_cancelled_turn()
                    break

                if (event := stream_event_object(event, "LangGraph")) is None:
                    continue

                bridge_events, stop_after_event = self._route_stream_event(
                    event=event,
                    recorder=recorder,
                    agent_cursor=agent_cursor,
                    open_cursors=open_cursors,
                    last_node_by_ns=last_node_by_ns,
                    ended_runs=ended_runs,
                    tool_state=tool_state,
                    acc=acc,
                    cancelled=cancelled,
                )
                for bridge_event in bridge_events:
                    yield bridge_event
                if stop_after_event:
                    await commit_cancelled_turn()
                    break
        except Exception as exc:
            for cursor in reversed(list(open_cursors.values())):
                recorder.safe_exit_cursor(cursor)
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            recorder.record_unit_exited(agent_cursor, reason="error")
            await self._purge_transient_context(recorder)
            raise
        except BaseException:
            # A timeout of the runner or a consumer that closed the stream. That is no error of
            # the framework, so none is recorded.
            for cursor in reversed(list(open_cursors.values())):
                recorder.safe_exit_cursor(cursor)
            recorder.safe_exit_cursor(agent_cursor)
            await commit_cancelled_turn()
            await self._purge_transient_context(recorder)
            raise
        finally:
            # The iterator belongs to the graph, whose tasks would otherwise outlive the turn.
            await aclose_quietly(stream)

    def _route_stream_event(
        self,
        *,
        event: dict[str, Any],
        recorder: AgentRecorder,
        agent_cursor: ExecutionCursor,
        open_cursors: dict[str, ExecutionCursor],
        last_node_by_ns: dict[tuple[str, ...], tuple[str, Any]],
        ended_runs: set[str],
        tool_state: dict[str, Any],
        acc: _LangGraphTurnAccumulator,
        cancelled: bool,
    ) -> tuple[tuple[AgentBridgeEvent, ...], bool]:
        if graph_chunk := graph_stream_chunk(event):
            if cancelled:
                return (), False
            mode_name, payload = graph_chunk
            bridge_events = tuple(graph_chunk_events(mode_name, payload))
            for bridge_event in bridge_events:
                if bridge_event.kind == "text_delta":
                    acc.accumulated += bridge_event.text
            return bridge_events, False

        track_open_units(event, recorder, agent_cursor, open_cursors, last_node_by_ns, ended_runs)
        bridge_events, stop_after_event = route_tool_cancellation_events(
            translate_stream_event(event, recorder, state=tool_state),
            tool_state,
            cancelled=cancelled,
        )
        for bridge_event in bridge_events:
            if bridge_event.kind == "text_delta":
                acc.accumulated += bridge_event.text
                acc.model_text_streamed = True
        return bridge_events, stop_after_event

    async def _finalize_done(
        self,
        acc: _LangGraphTurnAccumulator,
        agent_cursor: ExecutionCursor,
        recorder: AgentRecorder,
    ) -> AsyncIterator[AgentBridgeEvent]:
        """Choose the text of the ``done`` event, and speak an answer that was not streamed.

        - The model's tokens were streamed. They are the answer, unless the graph's last
          message differs: then a node changed the text, and the message is the reply that
          the graph keeps. The tokens have been spoken already.
        - A node wrote its answer without streaming it. The last message is the answer, but
          only if it is the assistant's: a graph can also end without one, and the last
          message is then what the user said.
        - Otherwise, what was streamed. The output of a model inside a chain is not used
          instead, since the chain may have dropped it on purpose.
        """
        accumulated = acc.accumulated
        if acc.model_text_streamed:
            if message_role(self._last_output) == "assistant":
                final_text = message_text(self._last_output)
                spoken_text = final_text if final_text else accumulated
            else:
                spoken_text = accumulated
        elif message_role(self._last_output) == "assistant":
            final_text = message_text(self._last_output)
            if accumulated:
                # The progress text was spoken, so ``done.text`` alone would not be.
                if final_text:
                    yield AgentBridgeEvent(kind="text_delta", text=final_text)
                spoken_text = accumulated + final_text
            else:
                spoken_text = final_text
        else:
            spoken_text = accumulated
        recorder.record_unit_exited(agent_cursor.as_committable(), reason=None)
        yield AgentBridgeEvent(
            kind="done",
            text=spoken_text,
            structured_output=self._last_output,
        )

    def snapshot_state(self) -> FrameworkStateSnapshot:
        fields: dict[str, Any] = {
            "framework": "langgraph",
            "graph": self._display_name,
            "thread_id": self._thread_id,
        }
        try:
            state = self._last_state_snapshot
            if state is not None:
                fields["checkpoint_id"] = _get_checkpoint_id(state)
                next_nodes = getattr(state, "next", None)
                if next_nodes is not None:
                    fields["next_nodes"] = list(next_nodes)
                metadata = getattr(state, "metadata", None) or {}
                if isinstance(metadata, dict):
                    fields["step"] = metadata.get("step")
        except Exception:  # pragma: no cover — missing checkpointer or fresh graph.
            logger.debug("snapshot_state: failed to fetch graph state", exc_info=True)
        return FrameworkStateSnapshot(
            fields=fields,
            kind="langgraph",
        )

    def apply_interruption(
        self,
        delivered_text: str,
        *,
        note: str | None = None,
        recorder: AgentRecorder | None = None,
    ) -> None:
        if note is not None:
            self._append_note(note)
            return
        journal = InterruptionJournal(
            recorder, kind="interrupt_truncate", state_ref=f"langgraph-{self._thread_id}"
        )
        if not journal.begin(self._serialize_framework_state):
            return
        pending_before = len(self._pending_state_mutations)
        try:
            self.replace_last_assistant_text(truncated_reply(delivered_text))
        except Exception as exc:
            journal.failed(exc)
            raise
        if len(self._pending_state_mutations) == pending_before:
            # The rewrite is complete, or this turn has no assistant message.
            journal.succeeded(self._serialize_framework_state)
            return
        # An async-only checkpointer makes the write later, when the pending
        # writes are flushed. The success record has to wait for it.
        #
        # A failed write that carries a journal is not retried, because the
        # journal already says that the interruption failed. Without a recorder
        # nothing was announced, so the write stays an ordinary, retried one.
        if recorder is not None:
            self._pending_state_mutations[-1] = replace(
                self._pending_state_mutations[-1], interruption=journal
            )

    def reset(self) -> None:
        self._thread_id = str(uuid.uuid4())
        self._resume_checkpoint_id = None
        self._last_output = None
        self._last_state_snapshot = None
        # The staged writes stay. Each has the config of its thread.
        self._checkpoint_baseline_needs_seed = False
        self._last_checkpoint_id = None
        self._transient_context_ids = []

    # ── History post-processing ───────────────────────────────────

    def replace_last_assistant_text(self, text: str) -> None:
        """Rewrite the last AI message in graph state to ``text``."""
        state = self._last_state_snapshot
        if state is None:
            self._pending_state_mutations.append(
                _PendingStateMutation("rewrite", text, self._config())
            )
            return
        update = self._rewrite_update_for_state(state, text)
        if update is not None:
            self._pending_state_mutations.append(
                _PendingStateMutation("state_update", update, self._config())
            )

    def _append_note(self, note: str) -> None:
        """Append an interruption note to the graph's history, for the next turn."""
        if not self._messages_key_uses_add_messages():
            return
        self._pending_state_mutations.append(
            _PendingStateMutation("append_note", note, self._config())
        )

    async def aclose(self) -> None:
        """Write the changes to the history that are still staged."""
        await self._flush_pending_state_mutations(NULL_RECORDER)

    # ── Internal ─────────────────────────────────────────────────

    # A compiled graph always has the async state methods, but they raise
    # NotImplementedError when its checkpointer is synchronous, as SqliteSaver is.

    async def _get_state(self, config: dict[str, Any]) -> Any:
        try:
            return await self._graph.aget_state(config)
        except NotImplementedError:
            return await asyncio.to_thread(self._graph.get_state, config)

    async def _update_state(self, config: dict[str, Any], values: dict[str, Any]) -> Any:
        try:
            return await self._graph.aupdate_state(config, values)
        except NotImplementedError:
            return await asyncio.to_thread(self._graph.update_state, config, values)

    async def _checkpoint_ids_since(
        self, config: dict[str, Any], baseline_checkpoint_id: str | None
    ) -> list[str]:
        """Read the history newest first, and stop at the baseline."""
        turn_ids: list[str] = []
        try:
            async for snapshot in self._graph.aget_state_history(config):
                checkpoint_id = _get_checkpoint_id(snapshot)
                if not checkpoint_id or checkpoint_id == baseline_checkpoint_id:
                    break
                turn_ids.append(checkpoint_id)
            return turn_ids
        except NotImplementedError:
            return await asyncio.to_thread(
                _sync_checkpoint_ids_since, self._graph, config, baseline_checkpoint_id
            )

    async def _seed_checkpoint_baseline(self, recorder: AgentRecorder) -> None:
        if not self._checkpoint_baseline_needs_seed:
            return
        self._checkpoint_baseline_needs_seed = False
        try:
            existing_state = await self._get_state(self._resume_config())
        except Exception as exc:
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            logger.warning(
                "Failed to seed checkpoint baseline for resumed thread",
                exc_info=True,
            )
            return
        self._last_checkpoint_id = _get_checkpoint_id(existing_state)
        self._last_state_snapshot = existing_state

    async def _flush_pending_state_mutations(self, recorder: AgentRecorder) -> None:
        pending = self._pending_state_mutations
        if not pending:
            return
        self._pending_state_mutations = []

        for index, mutation in enumerate(pending):
            try:
                if mutation.kind == "rewrite":
                    state = await self._get_state(mutation.config)
                    if _configurable(mutation.config, "thread_id") == self._thread_id:
                        self._last_state_snapshot = state
                    update = self._rewrite_update_for_state(state, str(mutation.payload))
                    if update is None:
                        if mutation.interruption is not None:
                            mutation.interruption.succeeded(
                                functools.partial(_serialize_state_values, state)
                            )
                        continue
                elif mutation.kind == "append_note":
                    update = self._interruption_note_update(str(mutation.payload))
                    if update is None:
                        continue
                else:
                    update = mutation.payload

                updated = await self._update_state(mutation.config, update)
            except Exception as exc:
                if mutation.interruption is not None:
                    # The journal already says that this interruption failed, so it is not
                    # tried again.
                    mutation.interruption.failed(exc)
                    self._pending_state_mutations = (
                        pending[index + 1 :] + self._pending_state_mutations
                    )
                else:
                    self._pending_state_mutations = pending[index:] + self._pending_state_mutations
                recorder.record_framework_error(ErrorInfo.from_exception(exc))
                logger.exception("Failed to flush pending LangGraph state mutation")
                raise

            try:
                if _configurable(mutation.config, "thread_id") == self._thread_id:
                    await self._advance_checkpoint_baseline(updated)
            except Exception as exc:
                # The write worked. A second one would append the note twice.
                recorder.record_framework_error(ErrorInfo.from_exception(exc))
                logger.warning(
                    "Failed to advance LangGraph checkpoint baseline after state write",
                    exc_info=True,
                )

            if mutation.interruption is not None:
                state = None
                try:
                    state = await self._get_state(mutation.config)
                    if _configurable(mutation.config, "thread_id") == self._thread_id:
                        self._last_state_snapshot = state
                except Exception as exc:
                    recorder.record_framework_error(ErrorInfo.from_exception(exc))
                    logger.warning(
                        "Failed to read LangGraph state after interruption write",
                        exc_info=True,
                    )
                mutation.interruption.succeeded(functools.partial(_serialize_state_values, state))

    def _interruption_note_update(self, note: str) -> dict[str, Any] | None:
        if not self._messages_key_uses_add_messages():
            return None
        return {self._messages_key or "messages": [{"role": "system", "content": note}]}

    def _build_input(
        self,
        text: str,
        context: list[dict[str, str]] | None = None,
    ) -> Any:
        if self._messages_key is None:
            return text
        # The graph has the history already, so only the instructions of this turn, such as
        # the caller's number, go in front of what the user said. They have an id, by which
        # :meth:`_purge_transient_context` deletes them after the turn.
        context_msgs = normalize_context_messages(context, own_history=True)
        self._transient_context_ids = []
        track = self._messages_key_uses_add_messages()
        messages: list[Any] = []
        for item in context_msgs:
            msg: dict[str, Any] = {"role": item["role"], "content": item["content"]}
            if track:
                msg_id = f"easycat-ctx-{uuid4().hex}"
                self._transient_context_ids.append(msg_id)
                msg["id"] = msg_id
            messages.append(msg)
        # Not ``("user", text)``: without a reducer LangGraph stores the value as it is, and
        # nodes that read ``message["content"]`` would fail.
        messages.append({"role": "user", "content": text})
        return {self._messages_key: messages}

    async def _purge_transient_context(self, recorder: AgentRecorder) -> None:
        """Delete the messages with this turn's context from the graph's history."""
        ids = self._transient_context_ids
        if not ids:
            return
        self._transient_context_ids = []
        # ``add_messages`` turns the role "remove" into a ``RemoveMessage``.
        removals = [{"role": "remove", "content": "", "id": mid} for mid in ids]
        try:
            await self._update_state(self._config(), {self._messages_key or "messages": removals})
        except Exception as exc:
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            logger.warning("Failed to purge transient context from LangGraph", exc_info=True)

    async def _commit_partial_assistant(self, text: str, recorder: AgentRecorder) -> None:
        """Write the part of the reply that was streamed before a cancel.

        The cancelled node never returned, so its reply is not in the history. Without
        it, :meth:`apply_interruption` would shorten the reply of the turn before.
        """
        if not text or not self._messages_key_uses_add_messages():
            return
        message = {
            "role": "assistant",
            "content": text,
            "id": f"easycat-partial-{uuid4().hex}",
        }
        try:
            await self._update_state(self._config(), {self._messages_key or "messages": [message]})
        except Exception as exc:
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            logger.warning("Failed to commit partial LangGraph turn on cancel", exc_info=True)

    async def _record_checkpoint_trail(
        self, config: dict[str, Any], baseline_checkpoint_id: str | None, recorder: AgentRecorder
    ) -> None:
        """Record each checkpoint that this turn created, oldest first.

        The events of the stream do not name them, so they come from the history of
        the checkpointer. It is read only back to the baseline, since every checkpoint
        may be a request to a remote store.
        """
        try:
            turn_ids = await self._checkpoint_ids_since(config, baseline_checkpoint_id)
        except Exception as exc:  # pragma: no cover — best-effort; remote checkpointer error.
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            logger.warning(
                "Checkpoint history walk failed; skipping checkpoint trail",
                exc_info=True,
            )
            return
        for checkpoint_id in dict.fromkeys(reversed(turn_ids)):
            recorder.record_state_snapshot(ref=f"langgraph:{checkpoint_id}")

    def _serialize_framework_state(self) -> bytes:
        state = self._last_state_snapshot
        if state is None:
            return b"{}"
        return _serialize_state_values(state)

    def _rewrite_update_for_state(self, state: Any, replacement: str) -> dict[str, Any] | None:
        """Return a state update without mutating the cached snapshot."""
        if self._turn_produced_no_assistant:
            logger.debug(
                "rewrite_last_ai: last turn produced no assistant output; "
                "skipping so the prior turn's reply isn't corrupted"
            )
            return None
        if not self._messages_key_uses_add_messages():
            logger.debug("rewrite_last_ai: messages channel has no reducer; skipping")
            return None
        values = getattr(state, "values", None) or {}
        key = self._messages_key or "messages"
        messages = values.get(key) if isinstance(values, dict) else None
        if not messages:
            return None

        for msg in reversed(messages):
            role = message_role(msg)
            if role == "user":
                # This turn wrote no reply. The next one back is the reply of an earlier
                # turn, which the user heard.
                logger.debug(
                    "rewrite_last_ai: no AI message after the latest user "
                    "message; skipping so prior history isn't corrupted"
                )
                return None
            if role == "assistant":
                msg = copy.deepcopy(msg)
                replace_message_text(msg, replacement)
                return {key: [msg]}
        return None

    async def _advance_checkpoint_baseline(self, updated_config: Any) -> None:
        """Move the checkpoint-trail baseline past a write between turns.

        A history rewrite creates a checkpoint. Without this, the walk of
        :meth:`_record_checkpoint_trail` would report it as part of the next turn.
        """
        cid = _configurable(updated_config, "checkpoint_id")
        if cid is None:
            state = await self._get_state(self._config())
            self._last_state_snapshot = state
            cid = _get_checkpoint_id(state)
        if cid:
            self._last_checkpoint_id = cid


# ── Helpers ──────────────────────────────────────────────────────


def _serialize_state_values(state: Any) -> bytes:
    values = getattr(state, "values", None)
    if values is None:
        return b"{}"
    return serialize_framework_state(_safe_values_for_serialization(values))


def _sync_checkpoint_ids_since(
    graph: Any,
    config: dict[str, Any],
    baseline_checkpoint_id: str | None,
) -> list[str]:
    """Walk a lazy sync history entirely in one worker thread."""
    turn_ids: list[str] = []
    for snapshot in graph.get_state_history(config):
        checkpoint_id = _get_checkpoint_id(snapshot)
        if not checkpoint_id or checkpoint_id == baseline_checkpoint_id:
            break
        turn_ids.append(checkpoint_id)
    return turn_ids


def _configurable(config: Any, key: str) -> str | None:
    """Return a value of a config's ``configurable``, or ``None`` if it has none."""
    configurable = config.get("configurable") if isinstance(config, dict) else None
    value = configurable.get(key) if isinstance(configurable, dict) else None
    return str(value) if value else None


def _get_checkpoint_id(state: Any) -> str | None:
    return _configurable(getattr(state, "config", None), "checkpoint_id")


def _is_add_messages_reducer(operator: Any) -> bool:
    """Whether ``operator`` is LangGraph's ``add_messages`` reducer.

    ``add_messages(format="langchain-openai")`` returns a ``functools.partial`` of it.
    """
    for _ in range(5):  # bounded unwrap of nested functools.partial wrappers
        if not isinstance(operator, functools.partial):
            break
        operator = operator.func
    try:
        from langgraph.graph.message import add_messages

        if operator is add_messages:
            return True
    except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
        pass
    if getattr(operator, "__module__", "") == "langgraph.graph.message":
        return True
    name = getattr(operator, "__name__", "") or ""
    qualname = getattr(operator, "__qualname__", "") or ""
    return "add_messages" in name or "add_messages" in qualname


def _pending_interrupts(state: Any) -> tuple[Any, ...]:
    """Return the interrupts that a finished run waits for.

    A checkpointer that does not report them in the stream still has them here.
    """
    try:
        return tuple(
            interrupt
            for task in getattr(state, "tasks", None) or ()
            for interrupt in getattr(task, "interrupts", None) or ()
        )
    except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
        return ()


def _bound_config(graph: Any) -> dict[str, Any]:
    """Return everything that ``with_config()`` bound to the graph, as a fresh dict.

    That is more than the thread id: tags, ``recursion_limit``, and each
    ``configurable`` key that the nodes read, such as a tenant id.
    """
    layers: list[dict[str, Any]] = []
    obj = graph
    for _ in range(5):  # The wrappers can nest, and each keeps its own config.
        if obj is None:
            break
        config = getattr(obj, "config", None)
        if isinstance(config, dict):
            layers.append(config)
        obj = getattr(obj, "bound", None)
    return merge_runnable_configs(layers)


def _messages_tail(state: Any, key: str = "messages") -> Any:
    values = getattr(state, "values", None)
    if isinstance(values, dict):
        msgs = values.get(key)
        if msgs:
            return msgs[-1]
    return None


def _safe_values_for_serialization(values: Any) -> Any:
    """Reduce a LangGraph state-values dict to JSON-safe primitives.

    Messages are converted to ``{"role", "content"}`` dicts; other
    values are passed through and ``default=str`` in the caller handles
    the rest.
    """
    if isinstance(values, dict):
        out: dict[str, Any] = {}
        for k, v in values.items():
            if isinstance(v, list) and v and any(hasattr(m, "type") for m in v):
                out[k] = [message_summary(m) for m in v]
            else:
                out[k] = v
        return out
    return values


__all__: Sequence[str] = ["LangGraphBridge"]
