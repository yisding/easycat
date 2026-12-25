"""Turns that the application starts: ``send_text()`` and ``prompt_agent()``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from easycat._internal.log_context import bind_turn
from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
)
from easycat.cancel import CancelToken
from easycat.events import (
    AgentDelta,
    SessionActionFailed,
    ToolCallDelta,
    ToolCallResult,
    ToolCallStarted,
    TurnStarted,
)
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecordKind
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session._types import SessionParts
from easycat.session.actions import SessionActions
from easycat.session.turn_manager import TurnManagerState
from tests._bridge_helpers import _TestBridgeBase
from tests.session._turn_helpers import (
    ReplyAgent,
    _config,
    _current_turn_log_context,
)


@pytest.mark.asyncio
async def test_send_text_runs_agent_without_audio() -> None:
    """``send_text`` runs the agent loop without touching audio I/O."""
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
        )
    )
    response = await session.send_text("hello")
    assert response == "Reply."


@pytest.mark.asyncio
async def test_text_turn_started_observation_never_installs_voice_identity() -> None:
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
        )
    )
    session._is_running = True
    observed_identity: list[TurnContext | None] = []
    session.event_bus.subscribe(
        TurnStarted, lambda _event: observed_identity.append(session._turn)
    )

    response = await session.send_text("hello")

    assert response == "Reply."
    assert observed_identity == [None]
    assert session._turn is None


@pytest.mark.asyncio
async def test_send_text_rechecks_admission_after_waiting_for_prior_work() -> None:
    """A stop that begins mid-admission cannot publish a new text task."""
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
        )
    )
    entered_cancel = asyncio.Event()
    release_cancel = asyncio.Event()

    async def pause_cancel_application_prompt() -> bool:
        entered_cancel.set()
        await release_cancel.wait()
        return True

    session._application_turns.cancel_application_prompt = pause_cancel_application_prompt  # type: ignore[method-assign]
    sending = asyncio.create_task(session.send_text("hello"))
    await asyncio.wait_for(entered_cancel.wait(), timeout=0.25)

    session._stopping = True
    release_cancel.set()

    with pytest.raises(RuntimeError, match="Session is stopping"):
        await asyncio.wait_for(sending, timeout=0.25)
    assert session._application_turns.active_text_turn is None
    assert session._application_turns.text_turn_cancel_token is None


@pytest.mark.asyncio
async def test_send_text_task_is_runtime_scoped_and_journaled() -> None:
    journal = InMemoryRingBuffer(capacity=64)
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
            journal=journal,
        )
    )

    response = await session.send_text("hello")

    assert response == "Reply."
    assert session._application_turns.active_text_turn is None
    assert session._application_turns.text_turn_cancel_token is None
    assert not session._runtime_scope.tasks("text_turn")
    records = [record for record in journal.read() if record.data.get("task_name") == "text_turn"]
    assert [record.name for record in records] == ["task_scheduled", "task_completed"]
    assert records[0].turn_id is not None
    assert records[0].turn_id == records[1].turn_id


@pytest.mark.asyncio
async def test_send_text_records_total_latency_metric() -> None:
    journal = InMemoryRingBuffer(capacity=64)
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
            journal=journal,
        )
    )

    assert await session.send_text("hello") == "Reply."

    metric = next(record for record in journal.read() if record.name == "text_turn_latency_ms")
    assert metric.kind == JournalRecordKind.METRIC
    assert metric.data["surface"] == "text_session"
    assert isinstance(metric.data["value"], float)
    # Latency is reported, not gated: no budget tags or alert records.
    assert "latency_budget_exceeded" not in metric.data
    assert not any(record.name == "latency_budget_exceeded" for record in journal.read())


@pytest.mark.asyncio
async def test_a_new_text_journals_how_much_of_the_replaced_reply_was_delivered() -> None:
    class _SlowOnTheFirstText(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            yield AgentBridgeEvent(kind="text_delta", text="Reply.")
            if turn_input.text == "first":
                await asyncio.Event().wait()
            yield AgentBridgeEvent(kind="done", text="Reply.")

    journal = InMemoryRingBuffer(capacity=64)
    config = SessionParts(
        runtime_mode="text_session", agent=_SlowOnTheFirstText(), journal=journal
    )
    session = Session(config)
    replying = asyncio.Event()
    session.on(AgentDelta, lambda _event: replying.set())
    first = asyncio.create_task(session.send_text("first"))
    await asyncio.wait_for(replying.wait(), 1)

    assert await session.send_text("second") == "Reply."

    await asyncio.gather(first, return_exceptions=True)
    [interruption] = [
        record for record in journal.read() if record.name == "assistant_interruption_notified"
    ]
    assert interruption.data == {
        "source": "text_session",
        "mode": "truncate",
        "text_spoken": "Reply.",
        "notified": True,
    }
    await session.stop()


@pytest.mark.asyncio
async def test_send_text_dispatches_tool_events_with_correlation() -> None:
    """The text path translates tool events via the shared dispatch.

    Regression guard for the de-duplication of the bridge-event switch:
    ``_execute_text_turn`` now routes tool_started/tool_delta/tool_result
    through ``emit_tool_event`` (the same translation the voice path uses),
    so the text path must still surface ``ToolCallStarted`` /
    ``ToolCallDelta`` / ``ToolCallResult`` stamped with the text turn's
    session_id and turn_id.
    """

    class _ToolStreamingAgent(_TestBridgeBase):
        async def invoke(
            self,
            turn_input: AgentTurnInput,
            recorder: AgentRecorder,
            cancel_token: CancelToken | None = None,
        ) -> AsyncIterator[AgentBridgeEvent]:
            _ = turn_input, recorder, cancel_token
            yield AgentBridgeEvent(kind="tool_started", tool_name="lookup", call_id="c1")
            yield AgentBridgeEvent(kind="tool_delta", text="partial", call_id="c1")
            yield AgentBridgeEvent(kind="tool_result", result="42", call_id="c1")
            yield AgentBridgeEvent(kind="text_delta", text="Done.")
            yield AgentBridgeEvent(kind="done", text="Done.")

    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=_ToolStreamingAgent(),
        )
    )
    started: list[ToolCallStarted] = []
    deltas: list[ToolCallDelta] = []
    results: list[ToolCallResult] = []
    session.event_bus.subscribe(ToolCallStarted, lambda e: started.append(e))
    session.event_bus.subscribe(ToolCallDelta, lambda e: deltas.append(e))
    session.event_bus.subscribe(ToolCallResult, lambda e: results.append(e))

    response = await session.send_text("hello")
    assert response == "Done."

    assert len(started) == 1
    assert started[0].tool_name == "lookup"
    assert started[0].call_id == "c1"
    assert len(deltas) == 1
    assert deltas[0].call_id == "c1"
    assert deltas[0].delta == "partial"
    assert len(results) == 1
    assert results[0].call_id == "c1"
    assert results[0].result == "42"

    # Every tool event must carry the text turn's correlation ids — the
    # text path runs outside the TurnManager's active-turn window, so the
    # ids are stamped by the dispatch rather than by Session._with_correlation.
    for event in (started[0], deltas[0], results[0]):
        assert event.session_id == session.session_id
        assert event.turn_id is not None
        assert event.turn_id.startswith("turn-")


@pytest.mark.asyncio
async def test_send_text_clears_turn_log_context_after_turn() -> None:
    """The caller task should not keep the text turn id after send_text returns."""
    bind_turn(None)
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
        )
    )

    assert await session.send_text("hello") == "Reply."
    assert _current_turn_log_context() == "-"


@pytest.mark.asyncio
async def test_send_text_drains_queued_session_actions() -> None:
    """A text turn runs the ``end_call`` that a tool queued.

    Left in the queue, it would be lost, and its ``no_interrupt=True`` would
    block every later barge-in.
    """
    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
            session_actions=actions,
        )
    )
    session.stop = AsyncMock()

    response = await session.send_text("hello")

    assert response == "Reply."
    session.stop.assert_awaited_once()
    assert not actions.has_pending
    assert not actions.no_interrupt


@pytest.mark.asyncio
async def test_unspoken_prompt_agent_drains_queued_session_actions() -> None:
    """``prompt_agent(speak=False)`` on a voice session drains like ``send_text``."""
    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(_config(session_actions=actions))
    session.stop = AsyncMock()

    response = await session.prompt_agent("wrap up", role="user", speak=False)

    assert response == "Reply."
    session.stop.assert_awaited_once()
    assert not actions.has_pending
    assert not actions.no_interrupt
    assert session._turn_manager.state is TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_send_text_end_call_really_stops_session_without_deadlock() -> None:
    """The drained ``end_call`` stops the session from inside the text-turn task."""
    actions = SessionActions()
    actions.end_call(reason="done")
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=ReplyAgent(),
            session_actions=actions,
        )
    )
    response = await asyncio.wait_for(session.send_text("hello"), timeout=5.0)

    assert response == "Reply."
    assert not actions.no_interrupt
    with pytest.raises(RuntimeError, match="stopped"):
        await session.send_text("again")


class _EndCallThenBlockAgent(_TestBridgeBase):
    """First turn queues ``end_call`` and stalls; later turns just reply."""

    def __init__(self, actions: SessionActions) -> None:
        super().__init__()
        self._actions = actions
        self.calls = 0
        self.first_started = asyncio.Event()

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder
        self.calls += 1
        if self.calls == 1:
            self._actions.end_call(reason="stale")
            self.first_started.set()
            assert cancel_token is not None
            await cancel_token.wait()
            return
        yield AgentBridgeEvent(kind="done", text="Reply.")


@pytest.mark.asyncio
async def test_superseded_send_text_fences_queued_session_actions() -> None:
    """A cancelled text turn drops its queued actions and clears ``no_interrupt``."""
    actions = SessionActions()
    agent = _EndCallThenBlockAgent(actions)
    session = Session(
        SessionParts(runtime_mode="text_session", agent=agent, session_actions=actions)
    )
    session.stop = AsyncMock()
    failed: list[SessionActionFailed] = []
    session.event_bus.subscribe(SessionActionFailed, failed.append)

    first = asyncio.create_task(session.send_text("first"))
    await asyncio.wait_for(agent.first_started.wait(), timeout=2.0)
    assert actions.no_interrupt

    response = await session.send_text("second")
    await asyncio.gather(first, return_exceptions=True)

    assert response == "Reply."
    session.stop.assert_not_awaited()
    assert not actions.has_pending
    assert not actions.no_interrupt
    assert [event.action.type for event in failed] == ["end_call"]


class _EndCallThenRaiseAgent(_TestBridgeBase):
    def __init__(self, actions: SessionActions) -> None:
        super().__init__()
        self._actions = actions

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        self._actions.end_call(reason="then failed")
        raise RuntimeError("boom")
        yield  # pragma: no cover


@pytest.mark.asyncio
async def test_failed_send_text_fences_queued_session_actions() -> None:
    """An agent error must not strand the turn's ``no_interrupt`` guard."""
    actions = SessionActions()
    session = Session(
        SessionParts(
            runtime_mode="text_session",
            agent=_EndCallThenRaiseAgent(actions),
            session_actions=actions,
        )
    )
    session.stop = AsyncMock()
    failed: list[SessionActionFailed] = []
    session.event_bus.subscribe(SessionActionFailed, failed.append)

    with pytest.raises(RuntimeError, match="boom"):
        await session.send_text("hello")

    session.stop.assert_not_awaited()
    assert not actions.has_pending
    assert not actions.no_interrupt
    assert [event.action.type for event in failed] == ["end_call"]
