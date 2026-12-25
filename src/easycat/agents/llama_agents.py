"""Run a LlamaIndex workflow as the agent of a call, in this process or on a server."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from typing import Any, Literal
from uuid import uuid4

from easycat._internal.concurrency import aclose_quietly
from easycat._internal.event_tasks import RuntimeTaskScope
from easycat._internal.teardown_budgets import (
    LLAMA_POST_CANCEL_AWAIT_TIMEOUT_S as _POST_CANCEL_AWAIT_TIMEOUT,
)
from easycat.agents._cancellation import until_cancelled
from easycat.agents._helpers import pass_note_to_hook, truncated_reply
from easycat.agents._interruption import journal_interruption
from easycat.agents._llama_events import (
    event_text,
    is_input_required_event,
    is_stop_event,
    load_remote_event,
    output_text,
    remote_result,
)
from easycat.agents._state_serialization import serialize_framework_state
from easycat.agents.base import (
    INTERRUPTION_NOTE,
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

_RESET_CLEANUP_TASK = "llama_reset_cleanup"
_RESET_CLEANUP_COHORT = "llama-reset-cleanup"
_CANCEL_CLEANUP_TASK = "llama_cancel_cleanup"
_CANCEL_CLEANUP_COHORT = "llama-cancel-cleanup"


class LlamaAgentsBridge:
    """Bridge for LlamaAgents / LlamaIndex Workflows.

    Pass ``workflow=`` to run a ``workflows.Workflow`` in this process, or ``client=`` or
    ``base_url=`` with ``workflow_name=`` to run one on a workflow server.

    The start event of a turn has the user's text under ``input_key`` ("message"), the
    conversation under ``context_key``, and the turn's id. After an interruption it also
    has a note about it, under ``interruption_note_key``.

    A workflow that waits for a person (``InputRequiredEvent``) speaks its question, and
    gets the user's next turn as the answer.

    With ``preserve_context``, the workflow's ``Context`` lives on from turn to turn. An
    interrupted run that did not stop cannot share its ``Context`` with the next one. It
    is then dropped, which the journal shows as ``LlamaWorkflowContextDropped``.
    """

    def __init__(
        self,
        workflow: Any | None = None,
        *,
        client: Any | None = None,
        base_url: str | None = None,
        workflow_name: str | None = None,
        input_key: str = "message",
        context_key: str | None = "context",
        turn_id_key: str | None = "turn_id",
        interruption_note_key: str | None = "easycat_interruption_note",
        preserve_context: bool = True,
        run_kwargs: dict[str, Any] | None = None,
        start_event_factory: Callable[[AgentTurnInput, dict[str, Any]], Any] | None = None,
        event_text_extractor: Callable[[Any], str | None] | None = None,
        human_response_event_factory: Callable[[AgentTurnInput], Any] | None = None,
        human_response_key: str = "response",
        human_response_step: str | None = None,
        display_name: str | None = None,
        include_internal_events: bool = False,
    ) -> None:
        remote_requested = client is not None or base_url is not None
        if workflow is not None and remote_requested:
            raise BridgeInputError("Pass either workflow= or client=/base_url=, not both")
        if workflow is None and not remote_requested:
            raise BridgeInputError("LlamaAgentsBridge requires workflow= or client=/base_url=")
        if client is not None and base_url is not None:
            raise BridgeInputError("Pass either client= or base_url=, not both")
        if remote_requested and not workflow_name:
            raise BridgeInputError("Remote LlamaAgentsBridge requires workflow_name=")

        if base_url is not None:
            try:
                from llama_agents.client import WorkflowClient
            except ImportError as exc:
                raise ImportError(
                    "llama-agents-client is required for remote LlamaAgentsBridge: "
                    "uv add 'easycat[llama-agents]'. "
                    "From the EasyCat repo, use: uv sync --extra llama-agents --group dev."
                ) from exc
            client = WorkflowClient(base_url=base_url)

        self._mode = "remote" if remote_requested else "local"
        self._workflow = workflow
        self._client = client
        self._workflow_name = workflow_name
        self._display_name = display_name or workflow_name or _workflow_name(workflow)
        self._input_key = input_key
        self._context_key = context_key
        self._turn_id_key = turn_id_key
        self._interruption_note_key = interruption_note_key
        self._preserve_context = preserve_context
        self._run_kwargs = dict(run_kwargs or {})
        self._start_event_factory = start_event_factory
        self._event_text_extractor = event_text_extractor
        self._human_response_event_factory = human_response_event_factory
        self._human_response_key = human_response_key
        self._human_response_step = human_response_step
        self._include_internal_events = include_internal_events

        self._ctx: Any = None
        self._remote_handler_id: str | None = None
        self._remote_event_sequence: int | Literal["now"] = -1
        self._active_handler_id: str | None = None
        self._pending_local_handler: Any = None
        self._pending_local_stream: AsyncIterator[Any] | None = None
        self._pending_remote_handler_id: str | None = None
        self._pending_interruption_note: str | None = None
        self._last_output: Any = None
        self._last_output_text = ""
        self._run_count = 0
        self._reset_cleanup_task_scope = RuntimeTaskScope(
            owner_label="llama-agents-reset-cleanup",
            member_name=_RESET_CLEANUP_TASK,
            cohort=_RESET_CLEANUP_COHORT,
            logger=logger,
            failure_message="LlamaAgents reset cleanup task failed",
            drop_if_closed=False,
        )
        self._cancel_cleanup_task_scope = RuntimeTaskScope(
            owner_label="llama-agents-cancel-cleanup",
            member_name=_CANCEL_CLEANUP_TASK,
            cohort=_CANCEL_CLEANUP_COHORT,
            logger=logger,
            failure_message="LlamaAgents bounded cancel task failed",
            drop_if_closed=False,
        )

    # ── AgentBridge interface ─────────────────────────────

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        cursor = ExecutionCursor(
            unit_id=f"llama-workflow-{uuid4().hex[:8]}",
            unit_kind=UnitKind.WORKFLOW_NODE,
            display_name=self._display_name,
            committable=False,
        )
        accumulated = ""
        with recorder.turn_cursor(cursor):
            if self._mode == "remote":
                stream = self._invoke_remote(turn_input, cancel_token)
            else:
                stream = self._invoke_local(turn_input, recorder, cancel_token)
            try:
                async for event in stream:
                    if event.kind == "text_delta":
                        accumulated += event.text
                    yield event
            finally:
                # A barge-in closes this generator, not the one it reads from. Close that one
                # now, since it stops the workflow.
                await aclose_quietly(stream)

            self._last_output_text = accumulated
            self._run_count += 1

        yield AgentBridgeEvent(
            kind="done",
            text=accumulated,
            structured_output=self._last_output,
        )

    def snapshot_state(self) -> FrameworkStateSnapshot:
        fields: dict[str, Any] = {
            "mode": self._mode,
            "workflow": self._display_name,
            "input_key": self._input_key,
            "preserve_context": self._preserve_context,
            "run_count": self._run_count,
            "active_handler_id": self._active_handler_id,
            "remote_handler_id": self._remote_handler_id,
            "remote_event_sequence": self._remote_event_sequence,
            "has_context": self._ctx is not None,
            "waiting_for_input": (
                self._pending_local_handler is not None
                or self._pending_remote_handler_id is not None
            ),
            "last_output_text": self._last_output_text,
        }
        return FrameworkStateSnapshot(fields=fields, kind="llama_agents")

    def apply_interruption(
        self,
        delivered_text: str,
        *,
        note: str | None = None,
        recorder: AgentRecorder | None = None,
    ) -> None:
        if note is not None:
            self._pending_interruption_note = note
            for target in (self._workflow, self._client):
                pass_note_to_hook(target, delivered_text, note)
            return
        journal_interruption(
            recorder,
            kind="interrupt_llama_workflow",
            state_ref=f"llama-{id(self):x}",
            serialize_state=self._serialize_framework_state,
            change=lambda: self._truncate_reply(delivered_text),
        )

    def replace_last_assistant_text(self, text: str) -> None:
        self._last_output_text = text
        for target in (self._workflow, self._client):
            fn = getattr(target, "replace_last_assistant_text", None)
            if callable(fn):
                try:
                    fn(text)
                except Exception:
                    logger.debug("LlamaAgents replace_last_assistant_text failed", exc_info=True)

    def reset(self) -> None:
        self._cancel_paused_run_later()
        for target in (self._workflow, self._client):
            fn = getattr(target, "reset", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    logger.debug("LlamaAgents reset delegate failed", exc_info=True)
        self._forget_run()
        self._remote_event_sequence = -1
        self._pending_interruption_note = None
        self._last_output = None
        self._last_output_text = ""
        self._run_count = 0

    def _forget_run(self) -> None:
        self._ctx = None
        self._remote_handler_id = None
        self._active_handler_id = None
        self._pending_local_handler = None
        self._pending_local_stream = None
        self._pending_remote_handler_id = None

    def _cancel_paused_run_later(self) -> None:
        """Stop a workflow that waits for an answer. It would wait forever otherwise."""
        if self._pending_local_handler is None and self._pending_remote_handler_id is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reset_cleanup_task_scope.create_task(
            self._cancel_paused_run(
                self._pending_local_handler,
                self._pending_local_stream,
                self._pending_remote_handler_id,
            ),
            task_name="easycat-llama-reset",
        )

    async def _cancel_paused_run(
        self, handler: Any, stream: AsyncIterator[Any] | None, handler_id: str | None
    ) -> None:
        if handler is not None:
            await self._best_effort_cancel(
                self._cancel_local_handler(handler),
                task_name="easycat-llama-cancel-paused-local",
            )
            await aclose_quietly(stream)
        if handler_id is not None:
            await self._best_effort_cancel(
                self._cancel_remote_handler(handler_id),
                task_name="easycat-llama-cancel-paused-remote",
            )

    async def aclose(self) -> None:
        """Stop a workflow that waits for an answer, and wait until it has stopped."""
        await self._cancel_paused_run(
            self._pending_local_handler,
            self._pending_local_stream,
            self._pending_remote_handler_id,
        )
        await asyncio.gather(*self._reset_cleanup_task_scope.tasks(), return_exceptions=True)
        await self._reset_cleanup_task_scope.release_standalone_if_empty()
        for target in (self._workflow, self._client):
            fn = getattr(target, "aclose", None)
            if callable(fn):
                try:
                    result = fn()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    logger.debug("LlamaAgents aclose delegate failed", exc_info=True)
        self._forget_run()

    # ── Local workflow mode ───────────────────────────────────────

    async def _invoke_local(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None,
    ) -> AsyncGenerator[AgentBridgeEvent, None]:
        assert self._workflow is not None

        handler = self._pending_local_handler
        if handler is not None:
            # First the answer, then the markers. If sending it fails, the workflow still
            # waits, and the next turn has to answer it instead of starting another.
            self._send_local_human_response(handler, turn_input)
            self._pending_local_handler = None
            # Go on with the same stream. A new one would start with the question again.
            events = self._pending_local_stream
            self._pending_local_stream = None
            if events is None:
                events = self._stream_local_events(handler)
        else:
            kwargs = dict(self._run_kwargs)
            start_payload = self._build_start_payload(turn_input)
            if self._start_event_factory is not None:
                kwargs["start_event"] = self._start_event_factory(turn_input, start_payload)
            else:
                kwargs.update(start_payload)
            if self._preserve_context and self._ctx is not None:
                kwargs["ctx"] = self._ctx

            handler = self._workflow.run(**kwargs)
            self._consume_start_interruption_note(start_payload)
            events = self._stream_local_events(handler)
        self._active_handler_id = _string_or_none(getattr(handler, "run_id", None))

        streamed_text = False
        cancelled = False
        failed = False
        # A pause ends the loop below, but must not close the stream that the next turn needs.
        guarded_events = _SuspendableSource(events) if events is not None else None
        try:
            if guarded_events is not None:
                async for workflow_event in until_cancelled(guarded_events, cancel_token):
                    if is_input_required_event(workflow_event):
                        guarded_events.suspend()
                        self._pending_local_handler = handler
                        self._pending_local_stream = events
                        self._last_output = workflow_event
                        text = self._extract_event_text(workflow_event)
                        if text:
                            yield AgentBridgeEvent(kind="text_delta", text=text)
                        return
                    if is_stop_event(workflow_event):
                        continue
                    delta = self._extract_event_text(workflow_event)
                    if delta:
                        streamed_text = True
                        yield AgentBridgeEvent(kind="text_delta", text=delta)

            if cancel_token is not None and cancel_token.is_cancelled:
                cancelled = True
                await self._cancel_local_handler(handler)

            if cancelled:
                self._last_output = await self._await_handler_best_effort(handler)
                return

            result = await handler if inspect.isawaitable(handler) else handler
            self._last_output = result
            if not streamed_text:
                text = output_text(result)
                if text:
                    yield AgentBridgeEvent(kind="text_delta", text=text)
        except (asyncio.CancelledError, GeneratorExit):
            # The consumer closed this turn, or its task was cancelled, without the token.
            cancelled = True
            await self._best_effort_cancel(
                self._cancel_local_handler(handler),
                task_name="easycat-llama-invoke-local-cancel",
            )
            raise
        except Exception:
            # The workflow failed. Its half-written ``Context`` must not reach the next turn.
            failed = True
            await self._best_effort_cancel(
                self._cancel_local_handler(handler),
                task_name="easycat-llama-invoke-local-failure",
            )
            raise
        finally:
            interrupted = cancelled or (cancel_token is not None and cancel_token.is_cancelled)
            if failed:
                self._ctx = None
                self._pending_local_handler = None
                self._pending_local_stream = None
            elif interrupted and not _handler_is_done(handler):
                # Still running, although it was cancelled. Its ``Context`` cannot start another
                # run, and could replay the rest of the reply that the user interrupted.
                self._ctx = None
                self._pending_local_handler = None
                self._pending_local_stream = None
                if self._preserve_context:
                    recorder.record_framework_error(
                        ErrorInfo(
                            type="LlamaWorkflowContextDropped",
                            message=(
                                "Interrupted local Llama workflow handler did not reach "
                                "a terminal state; its Context was dropped because it "
                                "cannot be safely reused. Workflow-internal ctx.store "
                                "state may be lost."
                            ),
                        )
                    )
            else:
                self._ctx = getattr(handler, "ctx", self._ctx)
                if interrupted:
                    # It ended, so its ``Context`` can go on, but nothing waits for an answer.
                    self._pending_local_handler = None
                    self._pending_local_stream = None
            self._active_handler_id = None

    def _stream_local_events(self, handler: Any) -> AsyncIterator[Any] | None:
        stream_events = getattr(handler, "stream_events", None)
        if not callable(stream_events):
            return None
        return stream_events(expose_internal=self._include_internal_events)

    def _send_local_human_response(self, handler: Any, turn_input: AgentTurnInput) -> None:
        ctx = getattr(handler, "ctx", None)
        send_event = getattr(ctx, "send_event", None)
        if not callable(send_event):
            raise BridgeInputError("Paused Llama workflow handler has no ctx.send_event()")
        event = self._build_human_response_event(turn_input)
        send_event(event, step=self._human_response_step)

    async def _best_effort_cancel(self, coro: Any, *, task_name: str) -> None:
        """Cancel a run while this task is itself being cancelled.

        A plain ``await`` would be cancelled before it reached the run. The cancel is a task
        of its own, and after the timeout it goes on without this turn.
        """
        task = self._cancel_cleanup_task_scope.create_task(
            coro,
            task_name=task_name,
        )
        assert task is not None
        caller = asyncio.current_task()
        cancellation_count = caller.cancelling() if caller is not None else 0
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_POST_CANCEL_AWAIT_TIMEOUT)
        except asyncio.CancelledError:
            # The run can report its own end with ``CancelledError``. Only a new cancel of
            # this task may leave here.
            if task.cancelled() and (caller is None or caller.cancelling() == cancellation_count):
                return
            raise
        except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
            pass
        finally:
            await self._cancel_cleanup_task_scope.release_standalone_if_empty()

    async def _cancel_local_handler(self, handler: Any) -> None:
        cancel_run = getattr(handler, "cancel_run", None)
        if callable(cancel_run):
            result = cancel_run()
            if inspect.isawaitable(result):
                await result
            return
        cancel = getattr(handler, "cancel", None)
        if callable(cancel):
            cancel()

    async def _await_handler_best_effort(self, handler: Any) -> Any:
        if not inspect.isawaitable(handler):
            return None
        is_done = getattr(handler, "is_done", None)
        if callable(is_done):
            try:
                cancellation_completed = bool(is_done())
            except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
                cancellation_completed = True
            if not cancellation_completed:
                # A step that ignores the cancel. Waiting for it would delay the barge-in.
                return None

        async def _await() -> Any:
            return await handler

        try:
            return await asyncio.wait_for(_await(), timeout=_POST_CANCEL_AWAIT_TIMEOUT)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return None

    # ── Remote WorkflowClient mode ────────────────────────────────

    async def _invoke_remote(
        self,
        turn_input: AgentTurnInput,
        cancel_token: CancelToken | None,
    ) -> AsyncGenerator[AgentBridgeEvent, None]:
        assert self._client is not None
        assert self._workflow_name is not None

        handler_id = self._pending_remote_handler_id
        # The server keeps the events of all turns of a handler. Go on after the last one,
        # or the workflow's earlier replies would be spoken again.
        reusing_handler = handler_id is not None or (
            self._preserve_context and self._remote_handler_id is not None
        )
        after_sequence = self._remote_event_sequence if reusing_handler else -1
        if handler_id is not None:
            # First the answer, then the marker. If sending it fails, the workflow still waits,
            # and the next turn has to answer it instead of starting another.
            await self._send_remote_human_response(handler_id, turn_input)
            self._pending_remote_handler_id = None
        else:
            start_payload = self._build_start_payload(turn_input)
            start_event: Any
            if self._start_event_factory is not None:
                start_event = self._start_event_factory(turn_input, start_payload)
            else:
                start_event = _start_event_from_payload(start_payload)

            handler_data = await self._client.run_workflow_nowait(
                self._workflow_name,
                handler_id=self._remote_handler_id if self._preserve_context else None,
                start_event=start_event,
            )
            self._consume_start_interruption_note(start_payload)
            handler_id = _string_or_none(getattr(handler_data, "handler_id", None))
            if handler_id is None:
                raise BridgeInputError(
                    "WorkflowClient.run_workflow_nowait() did not return handler_id"
                )

        self._remote_handler_id = handler_id
        self._active_handler_id = handler_id

        streamed_text = False
        cancelled = False
        event_stream = None
        try:
            event_stream = self._client.get_workflow_events(
                handler_id,
                include_internal_events=self._include_internal_events,
                after_sequence=after_sequence,
            )
            async for envelope in until_cancelled(event_stream, cancel_token):
                self._remote_event_sequence = getattr(
                    event_stream, "last_sequence", self._remote_event_sequence
                )
                workflow_event = load_remote_event(envelope)
                if is_input_required_event(workflow_event) or is_input_required_event(envelope):
                    self._pending_remote_handler_id = handler_id
                    self._last_output = workflow_event
                    delta = self._extract_event_text(workflow_event)
                    if delta is None and workflow_event is not envelope:
                        delta = self._extract_event_text(envelope)
                    if delta:
                        yield AgentBridgeEvent(kind="text_delta", text=delta)
                    self._active_handler_id = None
                    return
                if is_stop_event(workflow_event) or is_stop_event(envelope):
                    continue
                delta = self._extract_event_text(workflow_event)
                if delta is None and workflow_event is not envelope:
                    delta = self._extract_event_text(envelope)
                if delta:
                    streamed_text = True
                    yield AgentBridgeEvent(kind="text_delta", text=delta)

            if cancel_token is not None and cancel_token.is_cancelled:
                cancelled = True
                # An event that arrived with the cancel was dropped, but the stream has counted
                # it. Without this, the next turn would start with it.
                self._remote_event_sequence = getattr(
                    event_stream, "last_sequence", self._remote_event_sequence
                )
                await self._cancel_remote_handler(handler_id)
                # The handler has ended but stays on the server, which has the conversation. The
                # next turn starts from it, so its id is kept.
        except (asyncio.CancelledError, GeneratorExit):
            # The consumer closed this turn, or its task was cancelled, without the token.
            cancelled = True
            if event_stream is not None:
                self._remote_event_sequence = getattr(
                    event_stream, "last_sequence", self._remote_event_sequence
                )
            await self._best_effort_cancel(
                self._cancel_remote_handler(handler_id),
                task_name="easycat-llama-invoke-remote-cancel",
            )
            # The question may have been asked already. Nothing waits for the answer now.
            self._pending_remote_handler_id = None
            self._active_handler_id = None
            raise
        except Exception:
            # The connection or the server failed. The next turn starts a new run.
            await self._best_effort_cancel(
                self._cancel_remote_handler(handler_id),
                task_name="easycat-llama-invoke-remote-failure",
            )
            self._remote_handler_id = None
            self._pending_remote_handler_id = None
            self._active_handler_id = None
            raise
        finally:
            await aclose_quietly(event_stream)

        try:
            result_data = await self._client.get_handler(handler_id)
            self._last_output = remote_result(getattr(result_data, "result", None))
            if not self._preserve_context:
                # The next turn has a new handler, whose events start at the beginning.
                self._remote_event_sequence = -1
            if not cancelled:
                try:
                    _raise_if_remote_failed(result_data, self._workflow_name)
                except Exception:
                    # Do not start the next turn from a run that failed.
                    self._remote_handler_id = None
                    self._pending_remote_handler_id = None
                    raise
            if not streamed_text and not cancelled:
                text = output_text(self._last_output)
                if text:
                    yield AgentBridgeEvent(kind="text_delta", text=text)
        finally:
            self._active_handler_id = None

    async def _cancel_remote_handler(self, handler_id: str) -> None:
        cancel_handler = getattr(self._client, "cancel_handler", None)
        if callable(cancel_handler):
            result = cancel_handler(handler_id)
            if inspect.isawaitable(result):
                await result

    async def _send_remote_human_response(
        self,
        handler_id: str,
        turn_input: AgentTurnInput,
    ) -> None:
        send_event = getattr(self._client, "send_event", None)
        if not callable(send_event):
            raise BridgeInputError("WorkflowClient does not support send_event()")
        result = send_event(
            handler_id,
            self._build_human_response_event(turn_input),
            step=self._human_response_step,
        )
        if inspect.isawaitable(result):
            await result

    # ── Interruption helpers ──────────────────────────────────────

    def _serialize_framework_state(self) -> bytes:
        state = {
            "mode": self._mode,
            "workflow": self._display_name,
            "run_count": self._run_count,
            "active_handler_id": self._active_handler_id,
            "remote_handler_id": self._remote_handler_id,
            "remote_event_sequence": self._remote_event_sequence,
            "pending_interruption_note": self._pending_interruption_note,
            "waiting_for_input": (
                self._pending_local_handler is not None
                or self._pending_remote_handler_id is not None
            ),
            "last_output_text": self._last_output_text,
            "context": _jsonable_context(self._ctx),
        }
        return serialize_framework_state(state)

    def _truncate_reply(self, delivered_text: str) -> None:
        self._last_output_text = truncated_reply(delivered_text)
        # Queue the note in this mode too, so a stock workflow always learns
        # that its prior run was cut off, even when it has no interruption hook.
        self._pending_interruption_note = INTERRUPTION_NOTE

        target = self._workflow if self._mode == "local" else self._client
        hook = getattr(target, "apply_interruption", None)
        if callable(hook):
            hook(delivered_text)

    # ── Helpers ───────────────────────────────────────────────────

    def _build_start_payload(self, turn_input: AgentTurnInput) -> dict[str, Any]:
        payload: dict[str, Any] = {self._input_key: turn_input.text}
        if self._context_key is not None:
            payload[self._context_key] = turn_input.context
        if self._turn_id_key is not None and turn_input.turn_id is not None:
            payload[self._turn_id_key] = turn_input.turn_id
        if self._interruption_note_key is not None and self._pending_interruption_note:
            payload[self._interruption_note_key] = self._pending_interruption_note
        return payload

    def _consume_start_interruption_note(self, payload: Mapping[str, Any]) -> None:
        """Forget the interruption note once a run has started with it.

        Starting a run can fail. The next turn then sends the note again.
        """
        if self._interruption_note_key is None:
            return
        note = payload.get(self._interruption_note_key)
        if note is not None and self._pending_interruption_note == note:
            self._pending_interruption_note = None

    def _extract_event_text(self, event: Any) -> str | None:
        if self._event_text_extractor is not None:
            value = self._event_text_extractor(event)
            return None if value is None else str(value)
        return event_text(event)

    def _build_human_response_event(self, turn_input: AgentTurnInput) -> Any:
        if self._human_response_event_factory is not None:
            return self._human_response_event_factory(turn_input)
        return _human_response_event({self._human_response_key: turn_input.text})


def _workflow_name(workflow: Any) -> str:
    if workflow is None:
        return "LlamaAgentsWorkflow"
    name = getattr(workflow, "workflow_name", None)
    if isinstance(name, str) and name:
        return name
    return type(workflow).__name__


def _string_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _handler_is_done(handler: Any) -> bool:
    """Whether a run has ended. If that is not known, it counts as running."""
    is_done = getattr(handler, "is_done", None)
    if not callable(is_done):
        return False
    try:
        return bool(is_done())
    except Exception:
        logger.warning("Llama workflow handler is_done() probe failed", exc_info=True)
        return False


class _SuspendableSource:
    """A stream that stays open when the loop over it ends at a pause.

    ``until_cancelled`` closes its source. After :meth:`suspend` that does nothing.
    """

    def __init__(self, source: AsyncIterator[Any]) -> None:
        self._iter = source.__aiter__()
        self._suspended = False

    def __aiter__(self) -> _SuspendableSource:
        return self

    async def __anext__(self) -> Any:
        return await self._iter.__anext__()

    def suspend(self) -> None:
        self._suspended = True

    async def aclose(self) -> None:
        if self._suspended:
            return
        await aclose_quietly(self._iter)


_REMOTE_FAILURE_STATUSES = frozenset(
    {"failed", "failure", "error", "errored", "cancelled", "canceled"}
)


def _raise_if_remote_failed(handler_data: Any, workflow_name: str | None) -> None:
    status = getattr(handler_data, "status", None)
    status_str = getattr(status, "value", status)
    if not isinstance(status_str, str):
        return
    if status_str.lower() not in _REMOTE_FAILURE_STATUSES:
        return
    error = getattr(handler_data, "error", None)
    detail = str(error) if error else status_str
    name = workflow_name or "remote workflow"
    raise RuntimeError(f"Remote LlamaAgents workflow {name!r} {status_str}: {detail}")


def _start_event_from_payload(payload: dict[str, Any]) -> Any:
    from workflows.events import StartEvent

    return StartEvent(**payload)


def _human_response_event(payload: dict[str, Any]) -> Any:
    from workflows.events import HumanResponseEvent

    return HumanResponseEvent(**payload)


def _scrub_secret_keys(value: Any) -> Any:
    """Remove what looks like a secret from the state that goes into a debug bundle."""
    from easycat.journal.sanitize import _is_secret_name

    if isinstance(value, dict):
        return {k: _scrub_secret_keys(v) for k, v in value.items() if not _is_secret_name(str(k))}
    if isinstance(value, list):
        return [_scrub_secret_keys(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_secret_keys(item) for item in value)
    return value


def _jsonable_context(ctx: Any) -> Any:
    if ctx is None:
        return None
    to_dict = getattr(ctx, "to_dict", None)
    if callable(to_dict):
        try:
            return _scrub_secret_keys(to_dict())
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return type(ctx).__name__
    return _scrub_secret_keys(ctx)


__all__ = ["LlamaAgentsBridge"]
