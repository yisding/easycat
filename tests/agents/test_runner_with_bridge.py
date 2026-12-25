"""``AgentRunner`` around a bridge: what it passes on, and the history that it keeps beside it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from easycat.agents.base import (
    INTERRUPTION_NOTE,
    AgentBridgeEvent,
    AgentTurnInput,
)
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.cancel import CancelToken
from easycat.timeouts import AgentTimeoutError
from tests.agents._recorder_support import make_recorder, take_turn


class _FakeBridge:
    def __init__(self):
        self.invoke_called = False
        self.interruption_called = False
        self.reset_called = False
        self.replaced_text: str | None = None
        self.appended_note: str | None = None

    async def invoke(self, turn_input, recorder, cancel_token=None):
        self.invoke_called = True
        yield AgentBridgeEvent(kind="text_delta", text="bridged")
        yield AgentBridgeEvent(kind="done", text="bridged")

    def snapshot_state(self):
        from easycat.agents.base import FrameworkStateSnapshot

        return FrameworkStateSnapshot(fields={}, kind="fake")

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        if note is None:
            self.interruption_called = True
        else:
            self.appended_note = note

    def replace_last_assistant_text(self, text):
        self.replaced_text = text

    def reset(self):
        self.reset_called = True


class _CancelAwareBridge(_FakeBridge):
    async def invoke(self, turn_input, recorder, cancel_token=None):
        self.invoke_called = True
        if cancel_token and cancel_token.is_cancelled:
            return
        yield AgentBridgeEvent(kind="done", text="bridged")


class _ReplacingBridge(_FakeBridge):
    async def invoke(self, turn_input, recorder, cancel_token=None):
        _ = turn_input, recorder, cancel_token
        yield AgentBridgeEvent(kind="text_replace", text="stale", part_index=0)
        yield AgentBridgeEvent(kind="text_replace", text="correct", part_index=0)
        yield AgentBridgeEvent(kind="done")


class _CancellationIgnoringBridge(_FakeBridge):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(self, turn_input, recorder, cancel_token=None):
        _ = turn_input, recorder, cancel_token
        self.invoke_called = True
        self.started.set()
        await self.release.wait()
        yield AgentBridgeEvent(kind="text_delta", text="stale")
        yield AgentBridgeEvent(kind="done", text="stale")


class _CancellationIgnoringToolBridge(_FakeBridge):
    def __init__(self):
        super().__init__()
        self.tool_started = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(self, turn_input, recorder, cancel_token=None):
        _ = turn_input, recorder, cancel_token
        self.invoke_called = True
        yield AgentBridgeEvent(kind="tool_started", tool_name="write", call_id="call-1")
        self.tool_started.set()
        await self.release.wait()
        yield AgentBridgeEvent(kind="tool_started", tool_name="late", call_id="call-2")
        yield AgentBridgeEvent(kind="tool_delta", call_id="call-2", text="stale")
        yield AgentBridgeEvent(kind="tool_result", call_id="call-2", result="stale")
        yield AgentBridgeEvent(kind="tool_delta", call_id="call-1", text="finishing")
        yield AgentBridgeEvent(kind="tool_result", call_id="call-1", result="written")
        yield AgentBridgeEvent(kind="text_delta", text="stale")
        yield AgentBridgeEvent(kind="done", text="stale")


class _RepeatedToolIdBridge(_FakeBridge):
    def __init__(self):
        super().__init__()
        self.tools_started = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(self, turn_input, recorder, cancel_token=None):
        _ = turn_input, recorder, cancel_token
        yield AgentBridgeEvent(kind="tool_started", tool_name="first")
        yield AgentBridgeEvent(kind="tool_started", tool_name="second")
        self.tools_started.set()
        await self.release.wait()
        yield AgentBridgeEvent(kind="tool_result", result="first done")
        yield AgentBridgeEvent(kind="tool_result", result="second done")
        yield AgentBridgeEvent(kind="text_delta", text="stale")


async def test_agent_runner_wrapping_a_bridge_delegates_invoke():
    inner = _FakeBridge()
    runner = AgentRunner(inner)
    assert runner.is_bridge
    events = await take_turn(runner, "hello")
    assert inner.invoke_called
    assert [e.kind for e in events] == ["text_delta", "done"]


async def test_agent_runner_mirrors_replaced_text_into_shadow_history():
    runner = AgentRunner(_ReplacingBridge())

    events = await take_turn(runner, "hello")

    assert [event.kind for event in events] == ["text_replace", "text_replace", "done"]
    assert runner.history[-1] == {"role": "assistant", "content": "correct"}


async def test_wrapped_bridge_skips_already_cancelled_turn():
    inner = _CancelAwareBridge()
    runner = AgentRunner(inner)
    token = CancelToken()
    token.cancel()

    events = await take_turn(runner, "hello", token)

    assert events == []
    assert inner.invoke_called is False
    assert runner.history == []


async def test_wrapped_bridge_drops_output_after_cancellation():
    inner = _CancellationIgnoringBridge()
    runner = AgentRunner(inner)
    token = CancelToken()
    task = asyncio.create_task(take_turn(runner, "old", token))

    await asyncio.wait_for(inner.started.wait(), timeout=1)
    token.cancel()
    inner.release.set()

    assert await asyncio.wait_for(task, timeout=1) == []
    assert runner.history == []


async def test_wrapped_bridge_drains_inflight_tool_result_after_cancellation():
    inner = _CancellationIgnoringToolBridge()
    runner = AgentRunner(inner)
    token = CancelToken()
    task = asyncio.create_task(take_turn(runner, "old", token))

    await asyncio.wait_for(inner.tool_started.wait(), timeout=1)
    token.cancel()
    inner.release.set()

    events = await asyncio.wait_for(task, timeout=1)
    assert [(event.kind, event.call_id) for event in events] == [
        ("tool_started", "call-1"),
        ("tool_delta", "call-1"),
        ("tool_result", "call-1"),
    ]
    assert runner.history == []


async def test_wrapped_bridge_preserves_pending_tool_multiplicity_after_cancellation():
    inner = _RepeatedToolIdBridge()
    runner = AgentRunner(inner)
    token = CancelToken()
    task = asyncio.create_task(take_turn(runner, "old", token))

    await asyncio.wait_for(inner.tools_started.wait(), timeout=1)
    token.cancel()
    inner.release.set()

    events = await asyncio.wait_for(task, timeout=1)
    assert [event.kind for event in events] == [
        "tool_started",
        "tool_started",
        "tool_result",
        "tool_result",
    ]
    assert runner.history == []


async def test_a_cancelled_turn_may_end_before_the_result_of_its_tool():
    class Bridge(_FakeBridge):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            yield AgentBridgeEvent(kind="tool_started", tool_name="write", call_id="call-1")
            token.cancel()
            yield AgentBridgeEvent(kind="done", text="")

    token = CancelToken()

    events = await take_turn(AgentRunner(Bridge()), "old", token)

    assert [event.kind for event in events] == ["tool_started"]


def test_agent_runner_wrapping_a_bridge_delegates_history_ops():
    inner = _FakeBridge()
    runner = AgentRunner(inner)
    runner.apply_interruption("spoken")
    runner.replace_last_assistant_text("clean")
    runner.apply_interruption("", note=INTERRUPTION_NOTE)
    runner.reset()
    assert inner.interruption_called
    assert inner.replaced_text == "clean"
    assert inner.appended_note == INTERRUPTION_NOTE
    assert inner.reset_called


def test_agent_runner_is_warmupable():
    """The default wrapper must be warmupable so the inner bridge can warm.

    Without a ``warmup`` method, ``warmupable(AgentRunner)`` is ``None`` and
    the warmup loop skips the agent entirely.
    """
    from easycat.providers import warmupable

    runner = AgentRunner(_FakeBridge())
    assert warmupable(runner) is not None


async def test_agent_runner_warmup_delegates_to_inner_warmup():
    class _WarmupBridge(_FakeBridge):
        def __init__(self):
            super().__init__()
            self.warmed = False

        async def warmup(self):
            self.warmed = True

    inner = _WarmupBridge()
    runner = AgentRunner(inner)
    await runner.warmup()
    assert inner.warmed is True


async def test_agent_runner_warmup_noops_without_inner_warmup():
    """An agent with no ``warmup`` hook makes the runner's warmup a clean no-op."""

    class _PlainAgent:
        async def run(self, text: str) -> str:
            return text

    runner = AgentRunner(_PlainAgent())
    # Returns cleanly; nothing to forward to.
    await runner.warmup()


async def test_agent_runner_rollback_warmup_delegates_to_inner_bridge() -> None:
    class _RollbackBridge(_FakeBridge):
        def __init__(self) -> None:
            super().__init__()
            self.rolled_back = False

        async def rollback_warmup(self) -> None:
            self.rolled_back = True

    inner = _RollbackBridge()
    runner = AgentRunner(inner)

    await runner.rollback_warmup()

    assert inner.rolled_back is True


class _PostDoneHangingBridge:
    def __init__(self):
        self.closed = False

    async def invoke(self, turn_input, recorder, cancel_token=None):
        try:
            yield AgentBridgeEvent(kind="text_delta", text="ok")
            yield AgentBridgeEvent(kind="done", text="ok")
            await asyncio.Event().wait()
            yield AgentBridgeEvent(kind="text_delta", text="late")  # pragma: no cover
        finally:
            self.closed = True

    def snapshot_state(self):
        from easycat.agents.base import FrameworkStateSnapshot

        return FrameworkStateSnapshot(fields={}, kind="post-done-hanging")

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        pass

    def replace_last_assistant_text(self, text):
        pass

    def reset(self):
        pass


async def test_bridge_delegation_stops_after_done_without_timeout():
    inner = _PostDoneHangingBridge()
    runner = AgentRunner(inner, AgentRunnerConfig(timeout=None))

    events = await asyncio.wait_for(take_turn(runner, "hello"), timeout=5)

    assert [event.kind for event in events] == ["text_delta", "done"]
    assert inner.closed
    assert runner.history == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "ok"},
    ]


class _PrematureEOFBridge(_PostDoneHangingBridge):
    async def invoke(self, turn_input, recorder, cancel_token=None):
        try:
            yield AgentBridgeEvent(kind="text_delta", text="partial")
        finally:
            self.closed = True


async def test_bridge_delegation_rejects_eof_before_terminal_done():
    inner = _PrematureEOFBridge()
    runner = AgentRunner(inner, AgentRunnerConfig(timeout=None))

    with pytest.raises(RuntimeError, match="before a terminal done"):
        await take_turn(runner, "hello")

    assert inner.closed
    assert runner.history == []


async def test_bridge_delegation_closes_inner_stream_on_early_consumer_close():
    inner = _PostDoneHangingBridge()
    runner = AgentRunner(inner, AgentRunnerConfig(timeout=None))
    stream = runner.invoke(AgentTurnInput.from_text("hello"), make_recorder())

    first = await stream.__anext__()
    assert first == AgentBridgeEvent(kind="text_delta", text="ok")

    await stream.aclose()

    assert inner.closed
    assert runner.history == []


class _HangingBridge:
    async def invoke(self, turn_input, recorder, cancel_token=None):
        await asyncio.Event().wait()
        yield AgentBridgeEvent(kind="done", text="never")  # pragma: no cover

    def snapshot_state(self):
        from easycat.agents.base import FrameworkStateSnapshot

        return FrameworkStateSnapshot(fields={}, kind="hanging")

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        pass

    def replace_last_assistant_text(self, text):
        pass

    def reset(self):
        pass


async def test_bridge_delegation_honors_configured_timeout():
    runner = AgentRunner(_HangingBridge(), AgentRunnerConfig(timeout=0.05))
    with pytest.raises(AgentTimeoutError) as exc:
        await take_turn(runner, "hello")
    assert exc.value.timeout == 0.05
    assert runner.history == []


async def test_configured_timeout_keeps_bridge_iteration_in_caller_task():
    caller_task = asyncio.current_task()

    class TaskCapturingBridge(_FakeBridge):
        task: asyncio.Task[object] | None = None

        async def invoke(self, turn_input, recorder, cancel_token=None):
            _ = turn_input, recorder, cancel_token
            self.task = asyncio.current_task()
            yield AgentBridgeEvent(kind="done", text="ok")

    bridge = TaskCapturingBridge()
    runner = AgentRunner(bridge, AgentRunnerConfig(timeout=1.0))

    await take_turn(runner, "hello")

    assert bridge.task is caller_task


class _SucceedThenHangBridge:
    """Replies normally on the first turn, then hangs forever."""

    def __init__(self):
        self.turn = 0

    async def invoke(self, turn_input, recorder, cancel_token=None):
        self.turn += 1
        if self.turn == 1:
            yield AgentBridgeEvent(kind="text_delta", text="ok")
            yield AgentBridgeEvent(kind="done", text="ok")
            return
        await asyncio.Event().wait()
        yield AgentBridgeEvent(kind="done", text="never")  # pragma: no cover

    def snapshot_state(self):
        from easycat.agents.base import FrameworkStateSnapshot

        return FrameworkStateSnapshot(fields={}, kind="succeed-then-hang")

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        pass

    def replace_last_assistant_text(self, text):
        pass

    def reset(self):
        pass


async def test_bridge_timeout_leaves_no_dangling_user_entry():
    # Regression: a timed-out bridge turn must not record a user message into
    # the runner's advisory shadow history, since the inner bridge owns the
    # authoritative (partial) turn state and cannot be rolled back.
    runner = AgentRunner(_SucceedThenHangBridge(), AgentRunnerConfig(timeout=0.05))
    await take_turn(runner, "first")
    assert runner.history == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
    ]
    with pytest.raises(AgentTimeoutError):
        await take_turn(runner, "second")
    # The timed-out turn left the shadow history untouched (no orphan user
    # entry) so the next turn won't double-feed context.
    assert runner.history == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "ok"},
    ]


class _ContextCapturingBridge:
    def __init__(self):
        self.seen_contexts: list[list[dict[str, str]]] = []

    async def invoke(self, turn_input, recorder, cancel_token=None):
        self.seen_contexts.append(list(turn_input.context))
        yield AgentBridgeEvent(kind="text_delta", text=f"reply-{len(self.seen_contexts)}")
        yield AgentBridgeEvent(kind="done", text=f"reply-{len(self.seen_contexts)}")

    def snapshot_state(self):
        from easycat.agents.base import FrameworkStateSnapshot

        return FrameworkStateSnapshot(fields={}, kind="ctx")

    def apply_interruption(self, delivered_text: str, *, note: str | None = None, recorder=None):
        pass

    def replace_last_assistant_text(self, text):
        pass

    def reset(self):
        pass


async def test_bridge_delegation_forwards_runner_history_as_context():
    inner = _ContextCapturingBridge()
    runner = AgentRunner(inner)
    await take_turn(runner, "first")
    await take_turn(runner, "second")
    # First turn: no prior history -> empty context.
    assert inner.seen_contexts[0] == []
    # Second turn: prior user+assistant from turn 1 flow through as context.
    assert inner.seen_contexts[1] == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply-1"},
    ]


async def test_bridge_cannot_mutate_runner_history_through_forwarded_context() -> None:
    class MutatingContextBridge(_ContextCapturingBridge):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            if turn_input.context:
                turn_input.context[0]["content"] = "corrupted"
            async for event in super().invoke(turn_input, recorder, cancel_token):
                yield event

    inner = MutatingContextBridge()
    runner = AgentRunner(inner)

    await take_turn(runner, "first")
    await take_turn(runner, "second")

    assert runner.history[0] == {"role": "user", "content": "first"}


async def test_bridge_nonstring_event_text_does_not_commit_shadow_history() -> None:
    class InvalidTextBridge(_FakeBridge):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            yield AgentBridgeEvent(kind="done", text=["not", "text"])  # type: ignore[arg-type]

    runner = AgentRunner(InvalidTextBridge())

    with pytest.raises(TypeError, match="agent bridge done event text must be str"):
        await take_turn(runner, "hello")

    assert runner.history == []


async def test_bridge_done_with_none_text_falls_back_to_accumulated_stream() -> None:
    """``done.text = None`` after streamed deltas must not abort the turn."""

    class NoneTextDoneBridge(_FakeBridge):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            """Stream the reply as deltas, then end with a textless done."""
            yield SimpleNamespace(kind="text_delta", text="streamed ")
            yield SimpleNamespace(kind="text_delta", text="reply")
            yield SimpleNamespace(kind="done", text=None)

    runner = AgentRunner(NoneTextDoneBridge())

    events = await take_turn(runner, "hello")

    assert [getattr(event, "kind", None) for event in events] == [
        "text_delta",
        "text_delta",
        "done",
    ]
    assert runner.history == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "streamed reply"},
    ]


async def test_bridge_done_without_any_streamed_text_commits_user_turn_only() -> None:
    """A ``done`` event carrying no text at all still ends the turn cleanly."""

    class MissingTextDoneBridge(_FakeBridge):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            """End the turn with a done event that carries no text at all."""
            yield SimpleNamespace(kind="done")

    runner = AgentRunner(MissingTextDoneBridge())

    events = await take_turn(runner, "hello")

    assert [getattr(event, "kind", None) for event in events] == ["done"]
    assert runner.history == [{"role": "user", "content": "hello"}]


async def test_bridge_tool_event_with_none_text_passes_through() -> None:
    """Duck-typed tool events legitimately carry ``text=None``."""

    class NoneTextToolBridge(_FakeBridge):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            yield SimpleNamespace(
                kind="tool_started",
                text=None,
                tool_name="lookup",
                call_id="call-1",
            )
            yield AgentBridgeEvent(kind="done", text="answer")

    runner = AgentRunner(NoneTextToolBridge())

    events = await take_turn(runner, "hi")

    assert [getattr(event, "kind", None) for event in events] == ["tool_started", "done"]
    assert events[-1].text == "answer"


async def test_bridge_owned_history_capability_suppresses_runner_shadow_context():
    class HistoryOwningBridge(_ContextCapturingBridge):
        MANAGES_CONVERSATION_HISTORY = True

    inner = HistoryOwningBridge()
    runner = AgentRunner(inner)

    await take_turn(runner, "first")
    await take_turn(runner, "second")

    assert inner.seen_contexts == [[], []]
    assert runner.history == [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply-1"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "reply-2"},
    ]
