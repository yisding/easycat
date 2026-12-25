"""Turns that the application starts: ``send_text()`` and ``prompt_agent()``.

A text turn runs the agent and emits its reply as events. A spoken prompt goes through
``_spoken_reply``, like a turn of the caller. One of them runs at a time: the next one
cancels the last.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from easycat._internal import telemetry
from easycat._internal.log_context import bind_turn, reset_turn
from easycat._internal.teardown_budgets import (
    SESSION_APPLICATION_PROMPT_CANCEL_DRAIN_TIMEOUT_S,
)
from easycat.agents.base import AgentBridgeEvent
from easycat.agents.text_stream import AgentTextStream
from easycat.cancel import CancelToken
from easycat.events import (
    AgentDelta,
    AgentFinal,
    AgentRequestStarted,
    Error,
    ErrorStage,
    TurnEnded,
    TurnStarted,
    _mark_turn_started_observation,
)
from easycat.journal.records import JournalRecordKind
from easycat.session._streaming import emit_tool_event
from easycat.session._turn_context import TurnContext
from easycat.session.interruption import notify_bridge_interruption
from easycat.session.turn_manager import TurnManagerState, TurnPublication

if TYPE_CHECKING:
    from easycat.session._spoken_reply import SpokenReply
    from easycat.session._turn_parts import TurnParts

logger = logging.getLogger(__name__)

_APPLICATION_SYSTEM_TRIGGER = "Follow the application instruction above."


@dataclass
class _TextTurnStreamState:
    accumulated: str = ""
    text_stream: AgentTextStream = field(default_factory=AgentTextStream)
    structured_output: object | None = None
    pending_tool_calls: Counter[str | None] = field(default_factory=Counter)


class ApplicationTurns:
    """Runs a text turn or an application prompt, and cancels the one before it."""

    def __init__(self, parts: TurnParts, *, spoken_reply: SpokenReply) -> None:
        self._spoken_reply = spoken_reply
        self._tts = parts.tts
        self._turn = parts.turn
        self._turn_manager = parts.turn_manager
        self._agent_stage = parts.agent_stage
        self._run_ctx = parts.run_ctx
        self._journal_sink = parts.journal_sink
        self._journal_enabled = parts.journal_enabled
        self._runtime_scope = parts.runtime_scope
        self._session_id = parts.session_id
        self._interruption_mode = parts.config.interruption_mode
        self._session_actions = parts.wiring.session_actions
        self._drain_session_actions = parts.wiring.drain_session_actions
        self._fence_session_actions = parts.wiring.fence_session_actions
        self._caller_id_system_message = parts.wiring.caller_id_system_message
        self._cancel_turn = parts.wiring.cancel_turn
        self._reset_turn_state = parts.wiring.reset_turn_state
        self._stop = parts.wiring.stop
        self._emit = parts.wiring.emit

        # Held while one turn is cancelled and the next is started.
        self._agent_turn_lock = asyncio.Lock()
        self._active_text_turn: asyncio.Task[str] | None = None
        self._text_turn_cancel_token: CancelToken | None = None
        self._text_turn_accumulated = ""
        self._active_application_prompt: asyncio.Task[str] | None = None
        self._application_prompt_cancel_token: CancelToken | None = None
        self._prompt_turn_ids: set[str] = set()

    @property
    def active_text_turn(self) -> asyncio.Task[str] | None:
        return self._active_text_turn

    @property
    def text_turn_cancel_token(self) -> CancelToken | None:
        return self._text_turn_cancel_token

    @property
    def active_application_prompt(self) -> asyncio.Task[str] | None:
        return self._active_application_prompt

    @property
    def application_prompt_cancel_token(self) -> CancelToken | None:
        return self._application_prompt_cancel_token

    def owns(self, turn_id: str | None) -> bool:
        """Whether ``turn_id`` belongs to an application prompt, not to the caller."""
        return turn_id in self._prompt_turn_ids

    async def send_text(self, text: str, *, admit: Callable[[], bool]) -> str:
        """Carry out :meth:`Session.send_text`. A turn in progress is cancelled first."""
        async with self._agent_turn_lock:
            if not admit():
                raise RuntimeError("Session is stopping")
            await self.cancel_application_prompt()
            await self._cancel_active_text_turn(source="text_session")
            # Again, because a ``stop()`` can have begun meanwhile. No await may come
            # between this check and ``_active_text_turn``, which the stop cancels.
            if not admit():
                raise RuntimeError("Session is stopping")
            token = CancelToken()
            turn_id = f"turn-{uuid4().hex[:12]}"
            self._text_turn_cancel_token = token
            task = self._runtime_scope.create_journaled_task(
                self._execute_text_turn(text, token, turn_id=turn_id),
                name="text_turn",
                journal_sink=self._journal_sink,
                turn_id=turn_id,
            )
            task.add_done_callback(self._runtime_scope.log_task_exception)
            self._active_text_turn = task
        try:
            return await task
        finally:
            self._runtime_scope.discard(task)
            if self._active_text_turn is task:
                self._active_text_turn = None
            if self._text_turn_cancel_token is token:
                self._text_turn_cancel_token = None

    async def prompt_agent(
        self,
        text: str,
        *,
        role: Literal["system", "user"],
        speak: bool,
        admit: Callable[[], bool],
    ) -> str:
        """Carry out :meth:`Session.prompt_agent`."""
        async with self._agent_turn_lock:
            if not admit():
                raise RuntimeError("Session is stopping")
            await self._cancel_active_text_turn(source="application_prompt")
            await self.cancel_application_prompt()
            if not admit():
                raise RuntimeError("Session is stopping")
            # The caller can have started to speak since the session last looked, and
            # once more during the cancel.
            for _ in range(2):
                if self._turn_manager.state is TurnManagerState.IDLE:
                    break
                await self._cancel_turn(barge_in=False)
                if not admit():
                    raise RuntimeError("Session is stopping")
            # No await between this check and ``begin_application_turn()``.
            if self._turn_manager.state is not TurnManagerState.IDLE:
                raise RuntimeError(
                    "Cannot start an application turn while turn manager is "
                    f"{self._turn_manager.state.value}"
                )
            token = CancelToken()
            turn_id = f"turn-{uuid4().hex[:12]}"
            turn = TurnContext(turn_id=turn_id, cancel_token=token)
            self._turn_manager.begin_application_turn(turn_id, token)
            self._turn.set(turn)
            publication = TurnPublication(
                source="application",
                session_id=self._session_id,
                turn_id=turn_id,
                cancel_token=token,
                activity=self._turn_manager.capture_activity(),
                identity=self._turn.capture_identity(),
            )
            self._application_prompt_cancel_token = token
            self._prompt_turn_ids.add(turn_id)
            coroutine = self._execute_application_prompt(
                text,
                token,
                turn=turn,
                turn_id=turn_id,
                role=role,
                speak=speak,
                publication=publication,
            )
            task = self._runtime_scope.create_journaled_task(
                coroutine,
                name="application_prompt",
                journal_sink=self._journal_sink,
                turn_id=turn_id,
            )
            task.add_done_callback(self._runtime_scope.log_task_exception)
            self._active_application_prompt = task
        try:
            return await task
        finally:
            self._runtime_scope.discard(task)
            self._prompt_turn_ids.discard(turn_id)
            if self._active_application_prompt is task:
                self._active_application_prompt = None
            if self._application_prompt_cancel_token is token:
                self._application_prompt_cancel_token = None

    async def _cancel_active_text_turn(self, *, source: str) -> None:
        previous = self._active_text_turn
        if previous is None or previous.done():
            return
        delivered = self._text_turn_accumulated
        if self._text_turn_cancel_token:
            self._text_turn_cancel_token.cancel()
        previous.cancel()
        await asyncio.gather(previous, return_exceptions=True)
        self._runtime_scope.discard(previous)
        notified = notify_bridge_interruption(
            self._agent_stage,
            delivered,
            self._interruption_mode,
            ctx=self._run_ctx,
        )
        self._journal_sink.record_interruption(
            source=source,
            mode=self._interruption_mode,
            text_spoken=delivered,
            notified=notified,
        )

    async def cancel_application_prompt(
        self,
        *,
        drain_timeout_s: float = SESSION_APPLICATION_PROMPT_CANCEL_DRAIN_TIMEOUT_S,
    ) -> bool:
        """Cancel the running prompt. Returns whether it ended within a short wait.

        A prompt that resists is left to whoever called ``prompt_agent()``, so that it
        cannot hold up a barge-in or a stop.
        """
        previous = self._active_application_prompt
        if previous is None or previous.done():
            return True
        if self._application_prompt_cancel_token is not None:
            self._application_prompt_cancel_token.cancel()
        # The prompt cannot wait for itself when its agent, or a handler of its events,
        # calls this. The cancelled token ends it once the caller returns.
        if previous in self._tts.enclosing_turn_tasks():
            return False
        previous.cancel()
        done, _ = await asyncio.wait({previous}, timeout=drain_timeout_s)
        self._runtime_scope.discard(previous)
        return previous in done

    async def _execute_application_prompt(
        self,
        text: str,
        token: CancelToken,
        *,
        turn: TurnContext,
        turn_id: str,
        role: Literal["system", "user"],
        speak: bool,
        publication: TurnPublication,
    ) -> str:
        agent_text, system_prefix = self._application_agent_input(text, role)
        try:
            if speak:
                return await self._execute_spoken_application_prompt(
                    agent_text,
                    token,
                    turn=turn,
                    role=role,
                    system_prefix=system_prefix,
                    publication=publication,
                )
            return await self._execute_text_turn(
                agent_text,
                token,
                turn_id=turn_id,
                system_prefix_override=system_prefix,
                input_role=role,
                publication=publication,
            )
        finally:
            if publication.owns(turn):
                self._reset_turn_state()

    def _application_agent_input(
        self,
        text: str,
        role: Literal["system", "user"],
    ) -> tuple[str, str | None]:
        caller_prefix = self._caller_id_system_message()
        if role != "system":
            return text, caller_prefix
        application_prefix = (
            f"The application supplied this system instruction for the current turn:\n{text}"
        )
        system_prefix = (
            f"{caller_prefix}\n\n{application_prefix}" if caller_prefix else application_prefix
        )
        return _APPLICATION_SYSTEM_TRIGGER, system_prefix

    async def _execute_spoken_application_prompt(
        self,
        text: str,
        token: CancelToken,
        *,
        turn: TurnContext,
        role: Literal["system", "user"],
        system_prefix: str | None,
        publication: TurnPublication,
    ) -> str:
        turn_token = bind_turn(turn.id)
        try:
            if not publication.owns(turn):
                return ""
            # The turn before this one can have been muted.
            self._tts.set_playback_suppressed(False)
            await self._emit_turn_started_observation(publication)
            if not publication.owns(turn):
                return ""
            await self._emit(TurnEnded(session_id=self._session_id, turn_id=turn.id))
            if not publication.owns(turn):
                return ""
            await self._emit(AgentRequestStarted(session_id=self._session_id, turn_id=turn.id))
            if not publication.owns(turn):
                return ""
            return await self._spoken_reply.run(
                text,
                token,
                turn=turn,
                identity=publication.identity,
                activity=publication.activity,
                system_prefix_override=system_prefix,
                input_role=role,
            )
        finally:
            reset_turn(turn_token)

    async def _execute_text_turn(
        self,
        text: str,
        cancel_token: CancelToken | None = None,
        *,
        turn_id: str,
        system_prefix_override: str | None = None,
        input_role: Literal["system", "user"] = "user",
        publication: TurnPublication | None = None,
    ) -> str:
        response = ""
        t0 = time.monotonic()
        result_attr = "fail"
        agent_invoked = False
        actions_settled = False
        should_stop = False
        turn_token = bind_turn(turn_id)
        publication = publication or TurnPublication(
            source="text",
            session_id=self._session_id,
            turn_id=turn_id,
            cancel_token=cancel_token,
            activity=None,
        )
        try:
            if not self._text_publication_is_current(publication):
                return ""
            await self._emit_turn_started_observation(publication)
            if not self._text_publication_is_current(publication):
                return ""
            await self._emit(AgentRequestStarted(session_id=self._session_id, turn_id=turn_id))
            if not self._text_publication_is_current(publication):
                return ""
            self._text_turn_accumulated = ""
            agent_invoked = True
            response, structured_output = await self._stream_text_turn(
                text,
                cancel_token,
                turn_id=turn_id,
                system_prefix_override=system_prefix_override,
                input_role=input_role,
                is_current=lambda: self._text_publication_is_current(publication),
            )
            elapsed_ms = (time.monotonic() - t0) * 1000
            if not (
                cancel_token and cancel_token.is_cancelled
            ) and self._text_publication_is_current(publication):
                await self._emit(
                    AgentFinal(
                        text=response,
                        structured_output=structured_output,
                        session_id=self._session_id,
                        turn_id=turn_id,
                    )
                )
            should_stop = await self._settle_text_turn_actions(cancel_token, publication)
            actions_settled = True
            if self._journal_enabled:
                self._journal_sink.append_record(
                    kind=JournalRecordKind.METRIC,
                    name="text_turn_latency_ms",
                    turn_id=turn_id,
                    data={"value": elapsed_ms, "surface": "text_session"},
                )
            result_attr = "pass"
        except Exception as exc:
            elapsed_ms = (time.monotonic() - t0) * 1000
            logger.exception("Agent error in text_session send_text")
            telemetry.increment_counter(
                "easycat.session.errors.total",
                attributes={
                    "easycat.error_type": type(exc).__name__,
                    "easycat.surface": "agent_bridge",
                },
            )
            await self._emit(
                Error(
                    exception=exc,
                    stage=ErrorStage.AGENT,
                    session_id=self._session_id,
                    turn_id=turn_id,
                    elapsed_ms=elapsed_ms,
                )
            )
            raise
        finally:
            try:
                if agent_invoked and not actions_settled:
                    await self._fence_session_actions("text turn ended without completing")
                with telemetry.span(
                    "easycat.turn.commit",
                    {
                        "easycat.surface": "agent_bridge",
                        "easycat.result": result_attr,
                    },
                ):
                    telemetry.record_histogram(
                        "easycat.turn.latency",
                        time.monotonic() - t0,
                        {"easycat.surface": "agent_bridge", "easycat.result": result_attr},
                    )
                    telemetry.increment_counter(
                        "easycat.turns.total",
                        attributes={
                            "easycat.surface": "agent_bridge",
                            "easycat.result": result_attr,
                        },
                    )
                    if self._text_publication_is_current(publication):
                        await self._emit(TurnEnded(session_id=self._session_id, turn_id=turn_id))
            finally:
                reset_turn(turn_token)
        if should_stop:
            # ``stop()`` does not wait for the task that calls it.
            await self._stop()
        return response

    async def _stream_text_turn(
        self,
        text: str,
        cancel_token: CancelToken | None,
        *,
        turn_id: str,
        system_prefix_override: str | None = None,
        input_role: Literal["system", "user"] = "user",
        is_current: Callable[[], bool] = lambda: True,
    ) -> tuple[str, object | None]:
        """Ask the agent and emit its reply; returns the text and the structured output.

        ``_text_turn_accumulated`` follows along, so that a ``send_text()`` which cuts
        this turn off can tell the agent how much was delivered.
        """
        state = _TextTurnStreamState()
        text_turn = TurnContext(turn_id=turn_id, cancel_token=cancel_token or CancelToken())
        system_prefix = (
            system_prefix_override
            if system_prefix_override is not None
            else self._caller_id_system_message()
        )
        stream = self._agent_stage.execute_streaming(
            text,
            self._run_ctx,
            text_turn,
            cancel_token=cancel_token,
            system_prefix=system_prefix,
            input_role=input_role,
            commit_guard=is_current,
        )
        try:
            async for event in stream:
                # A bridge can ignore the cancel token. Drop what it still says, but
                # report the results of the tools it had started.
                if not is_current() or (cancel_token and cancel_token.is_cancelled):
                    if not await self._drain_cancelled_text_event(event, state, turn_id):
                        break
                    continue
                if await self._consume_text_event(event, state, turn_id):
                    break
        finally:
            await stream.aclose()
        return state.accumulated, state.structured_output

    async def _consume_text_event(
        self,
        event: AgentBridgeEvent,
        state: _TextTurnStreamState,
        turn_id: str,
    ) -> bool:
        """Handle one event of the agent; returns whether it is the last."""
        kind = getattr(event, "kind", None)
        if kind is None:
            return False
        if kind == "done":
            if getattr(event, "text", ""):
                state.accumulated = event.text
                state.text_stream.replace_final(event.text)
            if getattr(event, "structured_output", None) is not None:
                state.structured_output = event.structured_output
            return True
        if kind in {"text_delta", "text_replace"}:
            update = state.text_stream.apply(event)
            if update is None:  # pragma: no cover - guarded by kind
                return False
            state.accumulated = update.text
            self._text_turn_accumulated = state.accumulated
            if update.text == update.previous_text:
                return False
            await self._emit(
                AgentDelta(
                    text=event.text,
                    part_index=update.part_index,
                    replacement=update.operation == "replace",
                    session_id=self._session_id,
                    turn_id=turn_id,
                )
            )
            return False
        if kind == "tool_started":
            state.pending_tool_calls[getattr(event, "call_id", None)] += 1
        elif kind == "tool_result":
            self._finish_text_tool_call(state, getattr(event, "call_id", None))
        await self._emit_text_tool_event(event, kind, turn_id)
        return False

    async def _drain_cancelled_text_event(
        self,
        event: AgentBridgeEvent,
        state: _TextTurnStreamState,
        turn_id: str,
    ) -> bool:
        """Report tools that began before the cancellation; returns whether any still run."""
        kind = getattr(event, "kind", None)
        call_id = getattr(event, "call_id", None)
        if not state.pending_tool_calls or kind == "done":
            return False
        if kind == "tool_result" and state.pending_tool_calls[call_id] > 0:
            self._finish_text_tool_call(state, call_id)
            await self._emit_text_tool_event(event, kind, turn_id)
        elif kind == "tool_delta" and state.pending_tool_calls[call_id] > 0:
            await self._emit_text_tool_event(event, kind, turn_id)
        return bool(state.pending_tool_calls)

    @staticmethod
    def _finish_text_tool_call(state: _TextTurnStreamState, call_id: str | None) -> None:
        remaining = state.pending_tool_calls[call_id] - 1
        if remaining > 0:
            state.pending_tool_calls[call_id] = remaining
        else:
            state.pending_tool_calls.pop(call_id, None)

    async def _emit_text_tool_event(
        self,
        event: AgentBridgeEvent,
        kind: str,
        turn_id: str,
    ) -> None:
        await emit_tool_event(
            event,
            kind,
            emit=self._emit,
            session_id=self._session_id,
            turn_id=turn_id,
            tool_span=lambda: telemetry.span(
                "easycat.agent.tool",
                {
                    "easycat.stage": "agent",
                    "easycat.surface": "agent_bridge",
                },
            ),
        )

    async def _settle_text_turn_actions(
        self,
        cancel_token: CancelToken | None,
        publication: TurnPublication,
    ) -> bool:
        """Run the queued actions, or drop those of a cancelled turn.

        Returns whether an action asked the session to stop.
        """
        if (cancel_token and cancel_token.is_cancelled) or not self._text_publication_is_current(
            publication
        ):
            await self._fence_session_actions("text turn cancelled")
            return False
        try:
            return await self._drain_session_actions()
        finally:
            actions = self._session_actions()
            if actions is not None:
                actions.clear_no_interrupt()

    async def _emit_turn_started_observation(self, publication: TurnPublication) -> None:
        """Tell the application that a turn has started."""
        await self._emit(
            _mark_turn_started_observation(
                TurnStarted(
                    session_id=publication.session_id,
                    turn_id=publication.turn_id,
                )
            )
        )

    def _text_publication_is_current(self, publication: TurnPublication) -> bool:
        """Whether the turn is still the current one. A text session has no other turns."""
        if publication.identity is None:
            return True
        turn = publication.identity.value
        return turn is not None and publication.owns(turn)
