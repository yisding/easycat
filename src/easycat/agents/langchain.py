"""LangChain bridge — wraps a ``Runnable`` via ``astream_events(version="v2")``.

Shallow integration suitable for LCEL chains, LangChain agents, or any
other composition that is *not* built with LangGraph (LangGraph graphs
get the deeper :class:`LangGraphBridge`).  The bridge surfaces text
deltas, tool calls, and unit transitions into the EasyCat journal so
voice-side debugging and barge-in work uniformly across agent
frameworks.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from easycat._internal.concurrency import aclose_quietly
from easycat.agents._context import normalize_context_messages
from easycat.agents._helpers import truncated_reply
from easycat.agents._interruption import journal_interruption
from easycat.agents._langchain_events import (
    StreamState,
    _plain_chunk_text,
    close_top_ended_cursors,
    stream_event_object,
    translate_stream_event,
)
from easycat.agents._langchain_messages import (
    make_message,
    message_role,
    message_summary,
    replace_message_text,
)
from easycat.agents._state_serialization import serialize_framework_state
from easycat.agents.base import (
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

logger = logging.getLogger(__name__)


@dataclass
class _LangChainTurnAccumulator:
    """What :meth:`LangChainBridge._drive_stream` learned, for the code that runs after it."""

    accumulated: str = ""
    state: StreamState = field(default_factory=StreamState)
    # The outermost chain, whose output is the ``structured_output`` of the turn.
    root_run_id: str | None = None
    captured_output: Any = None
    captured_output_set: bool = False

    def watch_root_chain(self, event: dict[str, Any]) -> None:
        kind, run_id = event.get("event"), str(event.get("run_id") or "")
        if kind == "on_chain_start" and self.root_run_id is None and not event.get("parent_ids"):
            self.root_run_id = run_id or None
        elif kind == "on_chain_end" and run_id and run_id == self.root_run_id:
            data = event.get("data")
            self.captured_output = data.get("output") if isinstance(data, dict) else None
            self.captured_output_set = True


class LangChainBridge:
    """Wraps a LangChain ``Runnable`` via ``astream_events(version="v2")``.

    A LangGraph graph is a ``Runnable`` too, but needs :class:`LangGraphBridge`.

    Parameters
    ----------
    runnable:
        An LCEL chain, an ``AgentExecutor``, a language model, or any other
        ``Runnable``.
    display_name:
        The name of the agent in the journal (by default the runnable's class).
    input_key:
        The key of the user's text in the runnable's input dict. ``None`` passes
        the text itself as the input.
    history_key:
        The key of the earlier messages. ``None`` passes no history.
    messages_input:
        Pass one list of messages, the history and then the user's, instead of a
        dict. A language model on its own accepts nothing else, so
        ``auto_adapt_agent()`` sets this for one.
    include_types:
        A filter for ``astream_events``. LangChain compares it with the name of a
        custom event, so any filter also drops the text of
        ``dispatch_custom_event``. Use it only for a chain with very many events.
    session_id:
        The ``configurable.session_id`` of every turn, which
        ``RunnableWithMessageHistory`` requires. By default the id of the EasyCat
        session.
    config:
        A ``RunnableConfig`` for every turn, for example with the keys of a custom
        ``history_factory_config``. Its ``configurable.session_id`` wins over
        ``session_id``.
    """

    def __init__(
        self,
        runnable: Any,
        *,
        display_name: str | None = None,
        input_key: str | None = "input",
        history_key: str | None = "history",
        messages_input: bool = False,
        include_types: Sequence[str] | None = None,
        session_id: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        if runnable is None:
            raise BridgeInputError("LangChainBridge requires a non-None runnable=")
        if not hasattr(runnable, "astream_events"):
            raise BridgeInputError(
                "LangChainBridge requires a LangChain Runnable with astream_events(). "
                "Got: " + type(runnable).__name__
            )
        self._runnable = runnable
        self._display_name = display_name or type(runnable).__name__
        self._input_key = input_key
        self._history_key = history_key
        self._messages_input = messages_input
        self._include_types = list(include_types) if include_types is not None else None
        self._session_id = session_id
        self._base_config = dict(config) if config else None
        # For a bridge that runs without a session.
        self._fallback_session_id = f"easycat-{uuid4().hex}"
        self._message_history: list[Any] = []
        self._last_output: Any = None
        # The ``configurable`` of the last turn, by which :meth:`_history_store` finds
        # the store that the runnable used.
        self._resolved_configurable: dict[str, Any] | None = None

    # ── AgentBridge interface ─────────────────────────────

    def _stream_config(self, recorder: AgentRecorder) -> dict[str, Any]:
        config: dict[str, Any] = dict(self._base_config or {})
        self._resolved_configurable = self._configurable(recorder.context.session_id)
        config["configurable"] = self._resolved_configurable
        return config

    def _configurable(self, session_id: str = "") -> dict[str, Any]:
        """Return the ``configurable`` of a turn, always with the same ``session_id``.

        A ``RunnableWithMessageHistory`` keeps one conversation per id. The run id of
        the recorder is no substitute, since each turn has another.
        """
        configurable = dict((self._base_config or {}).get("configurable") or {})
        configurable.setdefault(
            "session_id", self._session_id or session_id or self._fallback_session_id
        )
        return configurable

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        agent_cursor = ExecutionCursor(
            unit_id=f"agent-{uuid4().hex[:8]}",
            unit_kind=UnitKind.AGENT,
            display_name=self._display_name,
            committable=False,
        )
        recorder.record_unit_entered(agent_cursor)

        acc = _LangChainTurnAccumulator()
        # The open cursors of the model calls, by LangChain ``run_id``.
        open_cursors: dict[str, ExecutionCursor] = {}

        drive = self._drive_stream(
            turn_input, recorder, agent_cursor, cancel_token, acc, open_cursors
        )
        try:
            async for bridge_event in drive:
                yield bridge_event
        finally:
            # A barge-in closes this generator, not the one it reads from. Close that one now:
            # its cleanup keeps the partial reply, which ``apply_interruption()`` needs.
            await aclose_quietly(drive)

        for cursor in reversed(list(open_cursors.values())):
            recorder.record_unit_exited(cursor.as_committable(), reason=None)
        open_cursors.clear()

        finalize = self._finalize_done(turn_input, recorder, agent_cursor, acc)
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
        acc: _LangChainTurnAccumulator,
        open_cursors: dict[str, ExecutionCursor],
    ) -> AsyncIterator[AgentBridgeEvent]:
        """Stream the events of one turn, and clean up after a failure or a cancel.

        What the caller needs afterwards is in ``acc`` and ``open_cursors``.
        """
        stream: AsyncIterator[dict[str, Any]] | None = None
        try:
            # Runs that ended while a parallel one was open above them. The recorder closes
            # units in the reverse order only, so they wait for it.
            ended_runs: set[str] = set()

            # A bound config of the wrong type fails here, inside the ``try``, so that the
            # agent's unit is closed as after any other failure.
            input_payload = self._build_input(turn_input.text, turn_input.context)
            stream_kwargs: dict[str, Any] = {
                "version": "v2",
                "config": self._stream_config(recorder),
            }
            if self._include_types is not None:
                stream_kwargs["include_types"] = self._include_types

            stream = self._runnable.astream_events(input_payload, **stream_kwargs)
            async for event in stream:
                if acc.state.should_stop(cancel_token, recorder):
                    break
                if (event := stream_event_object(event, "LangChain")) is None:
                    continue

                acc.watch_root_chain(event)
                bridge_events, stop_after_event = self._route_stream_event(
                    event=event,
                    recorder=recorder,
                    agent_cursor=agent_cursor,
                    open_cursors=open_cursors,
                    ended_runs=ended_runs,
                    acc=acc,
                )
                for bridge_event in bridge_events:
                    yield bridge_event
                if stop_after_event:
                    break
        except Exception as exc:
            for cursor in reversed(list(open_cursors.values())):
                recorder.safe_exit_cursor(cursor)
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            recorder.record_unit_exited(agent_cursor, reason="error")
            raise
        except BaseException:
            # A timeout of the runner or a consumer that closed the stream. That is no error of
            # the framework, so none is recorded.
            for cursor in reversed(list(open_cursors.values())):
                recorder.safe_exit_cursor(cursor)
            recorder.safe_exit_cursor(agent_cursor)
            # Keep the part of the turn that there was. Without it, a following
            # ``apply_interruption()`` would shorten the reply of the turn before.
            try:
                self._append_to_history(turn_input.text, acc.accumulated)
                self._mirror_partial_turn_to_store(turn_input.text, acc.accumulated)
            except Exception:
                logger.debug("Failed to preserve partial LangChain turn on cancel", exc_info=True)
            raise
        finally:
            # The iterator belongs to the runnable, whose tasks would otherwise outlive the turn.
            await aclose_quietly(stream)

    def _route_stream_event(
        self,
        *,
        event: dict[str, Any],
        recorder: AgentRecorder,
        agent_cursor: ExecutionCursor,
        open_cursors: dict[str, ExecutionCursor],
        ended_runs: set[str],
        acc: _LangChainTurnAccumulator,
    ) -> tuple[list[AgentBridgeEvent], bool]:
        self._handle_cursor_lifecycle(event, recorder, agent_cursor, open_cursors, ended_runs)
        bridge_events, stop_after_event = acc.state.pass_on(
            translate_stream_event(event, recorder, acc.state)
        )
        for bridge_event in bridge_events:
            if bridge_event.kind == "text_delta":
                acc.accumulated += bridge_event.text
        return bridge_events, stop_after_event

    async def _finalize_done(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        agent_cursor: ExecutionCursor,
        acc: _LangChainTurnAccumulator,
    ) -> AsyncIterator[AgentBridgeEvent]:
        """Choose the text of the ``done`` event, and add the turn to the history."""
        accumulated = acc.accumulated
        # A model on its own reports no chain, and its text is the output.
        self._last_output = acc.captured_output if acc.captured_output_set else accumulated

        # A step after the model can change the text, as in ``model | parser | str.upper``.
        # The model's tokens have been spoken already, but the history and ``done.text``
        # get what the chain returned.
        final_text = accumulated
        if acc.captured_output_set:
            output_text = _plain_chunk_text(acc.captured_output)
            if output_text and output_text != accumulated:
                final_text = output_text

        self._append_to_history(turn_input.text, final_text)
        if acc.state.cancelled:
            self._mirror_partial_turn_to_store(turn_input.text, final_text)
        recorder.record_unit_exited(agent_cursor.as_committable(), reason=None)
        yield AgentBridgeEvent(
            kind="done",
            text=final_text,
            structured_output=self._last_output,
        )

    def snapshot_state(self) -> FrameworkStateSnapshot:
        return FrameworkStateSnapshot(
            fields={
                "framework": "langchain",
                "runnable": self._display_name,
                "history_length": len(self._message_history),
            },
            kind="langchain",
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
        journal_interruption(
            recorder,
            kind="interrupt_truncate",
            state_ref=f"langchain-{id(self._message_history):x}",
            serialize_state=self._serialize_framework_state,
            change=lambda: self._rewrite_last_ai_content(truncated_reply(delivered_text)),
        )

    def reset(self) -> None:
        self._message_history.clear()
        self._last_output = None
        store = self._history_store()
        if store is not None:
            try:
                store.clear()
            except Exception:
                logger.debug("Failed to clear wrapped history store on reset", exc_info=True)

    # ── History post-processing ───────────────────────────────────

    def replace_last_assistant_text(self, text: str) -> None:
        """Replace the last reply, for example by its text without Markdown."""
        self._rewrite_last_ai_content(text)

    def _append_note(self, note: str) -> None:
        """Append an interruption note so the next turn sees it."""
        new_msg = make_message("system", note)
        self._message_history.append(new_msg)
        store = self._history_store()
        if store is not None:
            try:
                store.add_message(new_msg)
            except Exception:
                logger.debug(
                    "Failed to mirror interruption note into wrapped history store",
                    exc_info=True,
                )

    # ── Internal ─────────────────────────────────────────────────

    def _build_input(
        self,
        text: str,
        context: list[dict[str, str]] | None = None,
    ) -> Any:
        if self._messages_input:
            history = self._history_with_context(context)
            return [*history, make_message("user", text)]
        if self._input_key is None:
            return text
        payload: dict[str, Any] = {self._input_key: text}
        if self._history_key is not None:
            payload[self._history_key] = self._history_with_context(context)
        return payload

    def _history_with_context(self, context: list[dict[str, str]] | None) -> list[Any]:
        """Return the history, after the instructions of this turn, such as the caller's number.

        The bridge has the history already, so the user's and the assistant's messages in
        ``context`` are left out.
        """
        context_msgs = normalize_context_messages(context, own_history=True)
        if not context_msgs:
            return list(self._message_history)
        converted = [make_message(item["role"], item["content"]) for item in context_msgs]
        return [*converted, *self._message_history]

    def _append_to_history(self, user_text: str, assistant_text: str) -> None:
        """Extend message history after a successful turn."""
        self._message_history.append(make_message("user", user_text))
        if assistant_text:
            self._message_history.append(make_message("assistant", assistant_text))

    def _mirror_partial_turn_to_store(self, user_text: str, assistant_text: str) -> None:
        """Add a cancelled turn to the store of a ``RunnableWithMessageHistory``.

        The wrapper does that itself, but only at the end of a run.
        """
        store = self._history_store()
        if store is None:
            return
        try:
            store.add_message(make_message("user", user_text))
            if assistant_text:
                store.add_message(make_message("assistant", assistant_text))
        except Exception:
            logger.debug(
                "Failed to mirror partial turn into wrapped history store",
                exc_info=True,
            )

    def _rewrite_last_ai_content(self, replacement: str) -> None:
        _rewrite_last_ai_in(self._message_history, replacement)
        store = self._history_store()
        if store is None:
            return
        try:
            msgs = getattr(store, "messages", None)
            if not isinstance(msgs, list) or not msgs:
                return
            # ``messages`` can be a copy that the store read from a database, so a change to it
            # would be lost. Write the whole list back. It is copied first, since ``clear()``
            # of an in-memory store empties the list itself.
            rewritten = list(msgs)
            if not _rewrite_last_ai_in(rewritten, replacement):
                return
            clear = getattr(store, "clear", None)
            add_messages = getattr(store, "add_messages", None)
            add_message = getattr(store, "add_message", None)
            if callable(clear) and callable(add_messages):
                clear()
                add_messages(rewritten)
            elif callable(clear) and callable(add_message):
                clear()
                for message in rewritten:
                    add_message(message)
            else:
                # A store without methods to write to.
                _rewrite_last_ai_in(msgs, replacement)
        except Exception:
            logger.debug("Failed to mirror rewrite into wrapped history store", exc_info=True)

    def _history_store(self) -> Any | None:
        """Return the message store of a ``RunnableWithMessageHistory``, or ``None``.

        Such a runnable reads its history from there and ignores what the bridge passes,
        so each change to the history has to be made in both. The factory is called the
        way LangChain calls it (``RunnableWithMessageHistory._merge_configs``). Any other
        way could return the store of another conversation.
        """
        factory = getattr(self._runnable, "get_session_history", None)
        if not callable(factory):
            return None
        configurable = self._resolved_configurable or self._configurable()
        specs = getattr(self._runnable, "history_factory_config", None)
        keys = [spec.id for spec in specs] if specs else ["session_id"]
        values = {key: configurable.get(key) for key in keys}
        if None in values.values():
            return None
        try:
            if len(values) > 1:
                return factory(**values)
            return (
                factory(*values.values()) if inspect.signature(factory).parameters else factory()
            )
        except Exception:
            logger.debug("Failed to resolve wrapped history store", exc_info=True)
            return None

    def _serialize_framework_state(self) -> bytes:
        try:
            payload = [message_summary(m) for m in self._message_history]
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return b"[]"
        return serialize_framework_state(payload, fallback=b"[]")

    def _handle_cursor_lifecycle(
        self,
        event: dict[str, Any],
        recorder: AgentRecorder,
        agent_cursor: ExecutionCursor,
        open_cursors: dict[str, ExecutionCursor],
        ended_runs: set[str],
    ) -> None:
        """Open and close a unit for each model call. Tool calls have records of their own."""
        event_type = event.get("event")
        if event_type in ("on_chat_model_start", "on_llm_start"):
            run_id = str(event.get("run_id") or uuid4().hex[:8])
            if run_id in open_cursors:
                return
            cursor = ExecutionCursor(
                unit_id=f"model-{run_id}",
                unit_kind=UnitKind.MODEL_NODE,
                display_name=str(event.get("name") or "model"),
                parent_unit_id=agent_cursor.unit_id,
                committable=False,
            )
            recorder.record_unit_entered(cursor)
            open_cursors[run_id] = cursor
        elif event_type in ("on_chat_model_end", "on_llm_end"):
            run_id = str(event.get("run_id") or "")
            if run_id and run_id in open_cursors:
                ended_runs.add(run_id)
                close_top_ended_cursors(recorder, open_cursors, ended_runs)


# ── Helpers ──────────────────────────────────────────────────────


def _rewrite_last_ai_in(messages: list[Any], replacement: str) -> bool:
    """Replace the text of this turn's reply, and return whether there is one.

    The search stops at the user's message: the reply before it belongs to an earlier
    turn, which the user heard.
    """
    for msg in reversed(messages):
        role = message_role(msg)
        if role == "user":
            return False
        if role == "assistant":
            replace_message_text(msg, replacement)
            return True
    return False
