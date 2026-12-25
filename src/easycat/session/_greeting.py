"""Let the bot speak first.

The greeting is spoken once, as soon as somebody can hear it. On a phone that is when
the call is answered (:class:`~easycat.events.CallAnswered`: the inbound stream
starts, or the person called picks up). Anywhere else it is when the session has
started and its client is connected.

It takes the bypass path, so it plays while a classification gate still holds the
bot's audio back (the outbound answering-machine window). A second ``CallAnswered``,
as after a warm transfer, does not repeat it. A caller who starts talking over the
greeting interrupts it, as with any bot speech.

The controller owns the greeting task; Session's ``stop()`` delegates the task cancel
to :meth:`GreetingController.cancel`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from easycat._internal.task_scope import RuntimeScope
from easycat.events import CallAnswered, EventHandler, EventSubscription
from easycat.session._journal_sink import SessionJournalSink

logger = logging.getLogger(__name__)


class GreetingController:
    """Speaks the greeting once."""

    def __init__(
        self,
        *,
        greeting: str | None,
        greet_on_start: bool,
        wait_for_listener: Callable[[], Awaitable[None]] | None,
        transport_reports_answer: bool,
        synthesize: Callable[[str], Awaitable[None]],
        await_playout: Callable[[], Awaitable[None]],
        runtime_scope: RuntimeScope,
        journal_sink: SessionJournalSink,
        subscribe: Callable[[type, EventHandler], EventSubscription],
    ) -> None:
        self._greeting = greeting
        self._greet_on_start = greet_on_start
        self._wait_for_listener = wait_for_listener
        self._transport_reports_answer = transport_reports_answer
        self._synthesize = synthesize
        self._await_playout = await_playout
        self._runtime_scope = runtime_scope
        self._journal_sink = journal_sink

        self._spoken: bool = False
        self._task: asyncio.Task[Any] | None = None

        if self._greeting:
            subscribe(CallAnswered, self._on_call_answered)

    # ── Introspection (used by Session teardown / tests) ─────────

    @property
    def task(self) -> asyncio.Task[Any] | None:
        return self._task

    @property
    def spoken(self) -> bool:
        return self._spoken

    # ── When to speak ────────────────────────────────────────────

    def on_session_started(self) -> None:
        """Greet now, unless the transport is a phone that has not been answered yet."""
        if self._greet_on_start:
            self._schedule(self._wait_for_listener)

    def _on_call_answered(self, event: CallAnswered) -> None:
        if self._transport_reports_answer and event.direction is None:
            # The phone provider's report can arrive before the audio stream opens. The
            # transport says so itself, with a direction, as soon as there is sound.
            return
        self._schedule()

    def _schedule(self, wait_first: Callable[[], Awaitable[None]] | None = None) -> None:
        """Start speaking the greeting, unless it has been spoken or is under way.

        Synthesis runs in its own task, so that whoever reported the call, such as an
        outbound status callback, does not wait for it.
        """
        if self._spoken or not self._greeting:
            return
        if self._task is not None and not self._task.done():
            return
        task = self._runtime_scope.create_journaled_task(
            self._deliver(self._greeting, wait_first),
            name="greeting",
            journal_sink=self._journal_sink,
        )
        self._task = task
        task.add_done_callback(self._clear_task)

    def _clear_task(self, task: asyncio.Task[Any]) -> None:
        if self._task is task:
            self._task = None

    async def _deliver(
        self, greeting: str, wait_first: Callable[[], Awaitable[None]] | None
    ) -> None:
        await asyncio.sleep(0)
        try:
            if wait_first is not None:
                await wait_first()
            await self._synthesize(greeting)
            self._spoken = True
            # Stay "in progress" until the caller has heard it, not just until
            # it was synthesized, so speech over the tail still interrupts it.
            await self._await_playout()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("The greeting could not be spoken", exc_info=True)

    # ── Cancellation ─────────────────────────────────────────────

    def request_interrupt(self) -> bool:
        """Cancel a greeting the caller is talking over.

        Returns whether one was still playing; a second call for the same
        greeting returns ``False``. An interrupted greeting counts as spoken: a
        later ``CallAnswered`` does not repeat it.
        """
        task = self._task
        if task is None or task.done() or task.cancelling():
            return False
        self._spoken = True
        task.cancel()
        return True

    async def cancel(self) -> None:
        """Drain the in-flight greeting task (graceful stop path)."""
        task = self._task
        if task is not None and not task.done():
            await self._runtime_scope.cancel_and_drain("greeting")
        self._task = None

    def clear_task(self) -> None:
        """Drop the task handle without awaiting (force stop path)."""
        self._task = None


__all__ = ["GreetingController"]
