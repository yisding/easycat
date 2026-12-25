"""Reads the stream of an agent: its text goes to the TTS, and everything becomes an event.

A bridge event comes in, an :class:`~easycat.events.AgentDelta` or tool event goes out, and
``_sentence_buffer`` decides when the text so far is worth speaking.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

from easycat._internal.concurrency import aclose_quietly
from easycat.agents.text_stream import AgentTextStream, AgentTextUpdate
from easycat.events import (
    AgentDelta,
    Error,
    ErrorStage,
    ToolCallDelta,
    ToolCallResult,
    ToolCallStarted,
)
from easycat.session._sentence_buffer import SentenceBuffer
from easycat.session._turn_context import TurnContext
from easycat.tts.input import TTSInput

logger = logging.getLogger(__name__)


@dataclass
class AgentStreamResult:
    """Result returned by :func:`consume_agent_stream`."""

    text: str = ""
    structured_output: Any = None
    error: Exception | None = None
    interrupted: bool = False


async def emit_tool_event(
    event: Any,
    kind: str | None,
    *,
    emit: Callable[[Any], Awaitable[None]],
    session_id: str | None = None,
    turn_id: str | None = None,
    tool_span: Callable[[], AbstractContextManager[Any]] | None = None,
) -> bool:
    """Emit the ``ToolCall...`` event for a tool event of a bridge.

    Spoken replies and text turns both use this. A text turn passes the ids itself,
    because it is not the turn manager's active turn. ``tool_span`` returns a context
    manager to put around a ``ToolCallStarted``. Returns whether ``kind`` was a tool event.
    """
    if kind == "tool_started":
        span = tool_span() if tool_span is not None else nullcontext()
        with span:
            await emit(
                ToolCallStarted(
                    tool_name=event.tool_name,
                    call_id=event.call_id,
                    session_id=session_id,
                    turn_id=turn_id,
                )
            )
        return True
    if kind == "tool_delta":
        await emit(
            ToolCallDelta(
                call_id=event.call_id,
                delta=event.text,
                session_id=session_id,
                turn_id=turn_id,
            )
        )
        return True
    if kind == "tool_result":
        await emit(
            ToolCallResult(
                call_id=event.call_id,
                result=event.result,
                session_id=session_id,
                turn_id=turn_id,
            )
        )
        return True
    return False


async def consume_agent_stream(
    stream_factory: Callable[[], AsyncIterator[Any]],
    *,
    cancel_token: Any | None,
    tts_queue: asyncio.Queue[TTSInput | None],
    emit: Callable[[Any], Awaitable[None]],
    prepare_tts_payload: Callable[..., TTSInput],
    strip_md: bool,
    turn: TurnContext,
    first_tts_payload_ready: asyncio.Future[bool] | None = None,
    abort_event: asyncio.Event | None = None,
    is_active: Callable[[], bool] | None = None,
    on_tts_replacement_conflict: Callable[[], Awaitable[None]] | None = None,
    consumer_gone: Callable[[], bool] | None = None,
) -> AgentStreamResult:
    """Consume an :class:`AgentBridgeEvent` stream and queue TTS payloads.

    After a cancellation the stream is read on until its running tool calls are over. An
    error of the stream is reported and returned in the result, not raised.
    """
    consumer = _AgentStreamConsumer(
        cancel_token=cancel_token,
        tts_queue=tts_queue,
        emit=emit,
        prepare_tts_payload=prepare_tts_payload,
        strip_md=strip_md,
        turn=turn,
        first_tts_payload_ready=first_tts_payload_ready,
        abort_event=abort_event,
        is_active=is_active,
        on_tts_replacement_conflict=on_tts_replacement_conflict,
        consumer_gone=consumer_gone,
    )
    return await consumer.run(stream_factory)


class _AgentStreamConsumer:
    """What :func:`consume_agent_stream` keeps in mind while it reads."""

    def __init__(
        self,
        *,
        cancel_token: Any | None,
        tts_queue: asyncio.Queue[TTSInput | None],
        emit: Callable[[Any], Awaitable[None]],
        prepare_tts_payload: Callable[..., TTSInput],
        strip_md: bool,
        turn: TurnContext,
        first_tts_payload_ready: asyncio.Future[bool] | None,
        abort_event: asyncio.Event | None,
        is_active: Callable[[], bool] | None,
        on_tts_replacement_conflict: Callable[[], Awaitable[None]] | None,
        consumer_gone: Callable[[], bool] | None = None,
    ) -> None:
        self._cancel_token = cancel_token
        self._tts_queue = tts_queue
        self._emit = emit
        self._turn = turn
        self._first_tts_payload_ready = first_tts_payload_ready
        self._abort_event = abort_event
        self._is_active_callback = is_active
        self._on_tts_replacement_conflict = on_tts_replacement_conflict
        self._consumer_gone_callback = consumer_gone
        self._buffer = SentenceBuffer(
            tts_queue=tts_queue,
            prepare_tts_payload=prepare_tts_payload,
            strip_md=strip_md,
        )
        self.result = AgentStreamResult()
        self._text_stream = AgentTextStream()
        self._pending_tool_calls = 0
        self._done_received = False
        self._tts_suppressed_for_replacement = False

    async def run(self, stream_factory: Callable[[], AsyncIterator[Any]]) -> AgentStreamResult:
        stream: AsyncIterator[Any] | None = None
        try:
            stream = stream_factory()
            await self._consume(stream)
        except Exception as exc:
            self.result.error = exc
            logger.exception("Agent streaming error")
            await self._emit(Error(exception=exc, stage=ErrorStage.AGENT))
        finally:
            await self._finish(stream)
        return self.result

    # ── Phases ─────────────────────────────────────────────────────

    async def _consume(self, stream: AsyncIterator[Any]) -> None:
        async for event in stream:
            kind = getattr(event, "kind", None)
            if kind is None:
                continue
            if self._done_received:
                break
            if not self._is_active():
                break
            if self._cancel_token and self._cancel_token.is_cancelled:
                if not await self._consume_cancelled(event, kind):
                    break
                continue
            await self._consume_event(event, kind)
            if self._done_received:
                break

    async def _consume_cancelled(self, event: Any, kind: str) -> bool:
        """Drain in-flight tool calls after cancellation.

        Returns ``True`` to keep consuming (tool calls still pending) and
        ``False`` to stop.  Captures a trailing ``done`` payload either
        way so an interrupted stream still surfaces its partial result.
        """
        if not self.result.interrupted:
            self.result.interrupted = True
        if self._pending_tool_calls <= 0:
            if kind == "done":
                self._capture_done_payload(event)
            return False
        if kind == "tool_result":
            self._pending_tool_calls = max(0, self._pending_tool_calls - 1)
            await emit_tool_event(event, kind, emit=self._emit)
            return self._pending_tool_calls > 0
        if kind in ("tool_started", "tool_delta"):
            if kind == "tool_started":
                self._pending_tool_calls += 1
            await emit_tool_event(event, kind, emit=self._emit)
            return True
        if kind == "done":
            self._capture_done_payload(event)
            return False
        return True

    async def _consume_event(self, event: Any, kind: str) -> None:
        if kind in {"text_delta", "text_replace"}:
            await self._consume_text_update(event)
        elif kind == "tool_started":
            self._pending_tool_calls += 1
            await emit_tool_event(event, kind, emit=self._emit)
        elif kind in ("tool_delta", "tool_result"):
            if kind == "tool_result":
                self._pending_tool_calls = max(0, self._pending_tool_calls - 1)
            await emit_tool_event(event, kind, emit=self._emit)
        elif kind == "done":
            await self._consume_done(event)

    async def _consume_text_update(self, event: Any) -> None:
        update = self._text_stream.apply(event)
        if update is None:  # pragma: no cover - guarded by _consume_event
            return
        self.result.text = update.text
        if update.text == update.previous_text:
            return
        delta_event = AgentDelta(
            text=event.text,
            part_index=update.part_index,
            replacement=update.operation == "replace",
        )
        gate = self._first_tts_payload_ready
        if gate is None or gate.done():
            await self._consume_ungated_text_update(update, delta_event)
            return

        await self._consume_gated_text_update(update, delta_event, gate)

    async def _consume_ungated_text_update(
        self,
        update: AgentTextUpdate,
        delta_event: AgentDelta,
    ) -> None:
        await self._emit(delta_event)
        if not self._is_active():
            return
        if self._turn.first_agent_time is None:
            self._turn.first_agent_time = time.monotonic()
        await self._queue_text_update(update)

    async def _consume_gated_text_update(
        self,
        update: AgentTextUpdate,
        delta_event: AgentDelta,
        gate: asyncio.Future[bool],
    ) -> None:
        if self._turn.first_agent_time is None:
            self._turn.first_agent_time = delta_event.timestamp

        queued = False
        try:
            # Before the handlers of AgentDelta run, so that the TTS provider works
            # meanwhile. The gate keeps its audio back until they are done.
            queued = await self._queue_text_update(update)
            await self._emit(delta_event)
        except BaseException:
            if queued and not gate.done():
                gate.set_result(False)
            raise
        else:
            if queued and not gate.done():
                gate.set_result(True)

    async def _queue_text_update(self, update: AgentTextUpdate) -> bool:
        if self._tts_suppressed_for_replacement:
            return False
        if update.operation == "append" and update.appended_text is not None:
            return await self._buffer.add_delta(update.appended_text)
        if not self._buffer.has_payloads:
            return await self._buffer.replace_pending(update.text)
        if update.appended_text is not None:
            # A full-part replacement that only extends the current response
            # is still safe after speech started; synthesize only its suffix.
            return await self._buffer.add_delta(update.appended_text)
        await self._suppress_tts_after_replacement()
        return False

    async def _suppress_tts_after_replacement(self) -> None:
        """Silence the rest of this turn: the agent has changed text that was spoken."""
        if self._tts_suppressed_for_replacement:
            return
        self._tts_suppressed_for_replacement = True
        self._buffer.suppress()
        while not self._tts_queue.empty():
            self._tts_queue.get_nowait()
        logger.warning("Agent text replacement crossed the admitted TTS boundary; speech cut off")
        callback = self._on_tts_replacement_conflict
        if callback is not None:
            try:
                await callback()
            except Exception:
                logger.exception("Failed to cut off TTS after an agent text replacement")

    async def _consume_done(self, event: Any) -> None:
        if event.text:
            if not self.result.text:
                self._buffer.replace(event.text)
            self.result.text = event.text
            self._text_stream.replace_final(event.text)
        if getattr(event, "structured_output", None) is not None:
            self.result.structured_output = event.structured_output
        queued = await self._buffer.flush()
        self._resolve_first_tts_payload_gate(queued)
        self._done_received = True

    def _capture_done_payload(self, event: Any) -> None:
        if event.text:
            self.result.text = event.text
            self._text_stream.replace_final(event.text)
        if getattr(event, "structured_output", None) is not None:
            self.result.structured_output = event.structured_output

    # ── Teardown ───────────────────────────────────────────────────

    async def _finish(self, stream: AsyncIterator[Any] | None) -> None:
        """Close the stream, queue the last text and stop the TTS consumer.

        The consumer waits for the stop sentinel, so it is sent whichever step
        fails or is cancelled.
        """
        succeeded = False
        try:
            # Close it now: an agent stream that is left half read by a barge-in
            # would otherwise hold its connection until it is garbage collected.
            await aclose_quietly(stream)
            if self._stream_succeeded():
                self._resolve_first_tts_payload_gate(await self._buffer.flush())
                succeeded = True
        finally:
            if not succeeded:
                self._reject_first_tts_payload_gate()
            await self._send_stop_sentinel(consumer_draining=succeeded)

    def _stream_succeeded(self) -> bool:
        return (
            self.result.error is None
            and (not self._cancel_token or not self._cancel_token.is_cancelled)
            and not (self._abort_event and self._abort_event.is_set())
            and self._is_active()
        )

    async def _send_stop_sentinel(self, *, consumer_draining: bool) -> None:
        """Tell the TTS consumer that no more text is coming.

        A live consumer must get the sentinel, or it waits for text forever and the
        turn never ends. So wait for room in the bounded queue while it drains.

        The agent timeout cancels only this producer, and that cancel can land
        during the wait. The consumer still needs the sentinel then, so wait
        again and pass the cancel on afterwards. A second cancel means the turn
        itself is being torn down, which cancels the consumer too.

        A barge-in cancels the consumer alongside this producer. Nobody makes
        room any more and the sentinel is moot, so it is dropped if the queue
        is full.
        """
        cancelled: asyncio.CancelledError | None = None
        while consumer_draining or not self._consumer_is_gone():
            try:
                await self._tts_queue.put(None)
                break
            except asyncio.CancelledError as exc:
                cancelled = exc
                consumer_draining = False
                task = asyncio.current_task()
                if task is not None and task.cancelling() > 1:
                    break
        else:
            try:
                self._tts_queue.put_nowait(None)
            except asyncio.QueueFull:
                logger.debug("tts_queue full; skipping stop sentinel (consumer already stopped)")
        if cancelled is not None:
            raise cancelled

    def _resolve_first_tts_payload_gate(self, queued: bool) -> None:
        gate = self._first_tts_payload_ready
        if queued and gate is not None and not gate.done():
            gate.set_result(True)

    def _reject_first_tts_payload_gate(self) -> None:
        gate = self._first_tts_payload_ready
        if gate is not None and not gate.done():
            gate.set_result(False)

    def _is_active(self) -> bool:
        callback = self._is_active_callback
        return callback is None or callback()

    def _consumer_is_gone(self) -> bool:
        """Whether the TTS consumer has stopped, is being torn down, or is not known."""
        callback = self._consumer_gone_callback
        return callback is None or callback()
