"""AC2.6e, AC2.6f, AC2A.7b: GenericWorkflowBridge shallow + deep mode."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from easycat.agents.base import (
    AgentTurnInput,
    BridgeInputError,
    ExecutionCursor,
    RecorderContext,
    ShallowModeInterruptionError,
    UnitKind,
)
from easycat.agents.recorder import JournalAgentRecorder
from easycat.agents.workflow import GenericWorkflowBridge
from easycat.journal import InMemoryRingBuffer, JournalRecordKind
from easycat.journal.artifacts import InMemoryArtifactStore
from tests._sessions import make_text_session
from tests.agents._recorder_support import make_recorder


class _ShallowWorkflow:
    """Minimal shallow-mode workflow."""

    async def on_user_turn(self, text: str) -> str:
        return f"Echo: {text}"


class _ShallowStreamingWorkflow:
    """Shallow-mode with streaming."""

    async def on_user_turn(self, text: str) -> str:
        return f"Echo: {text}"

    async def on_user_turn_streaming(self, text: str) -> AsyncIterator[str]:
        for word in text.split():
            yield word + " "


class _DeepWorkflow:
    """Deep-mode workflow that calls recorder methods."""

    async def on_user_turn(
        self,
        text: str,
        *,
        recorder: JournalAgentRecorder | None = None,
        cancel_token=None,
    ) -> AsyncIterator[str]:
        if recorder is not None:
            cursor = ExecutionCursor(
                unit_id="classifier",
                unit_kind=UnitKind.SPECIALIST,
                display_name="IntentClassifier",
            )
            recorder.record_unit_entered(cursor)
            recorder.record_unit_exited(cursor, reason="done")

            recorder.record_tool_call(phase="start", name="lookup")
            recorder.record_tool_call(phase="result", name="lookup")

        yield f"Deep: {text}"


class _InterruptibleShallowWorkflow:
    """Shallow workflow that opts into interruption."""

    async def on_user_turn(self, text: str) -> str:
        return f"Echo: {text}"

    def apply_interruption(self, delivered_text: str) -> None:
        pass  # Accept interruption.


class _ShallowRequiredCancelTokenWorkflow:
    """Shallow workflow (no recorder) that requires cancel_token."""

    async def on_user_turn(self, text: str, *, cancel_token) -> str:
        return f"Echo: {text}"


class _StreamingWithRequiredCancelTokenFallback:
    """Shallow streaming workflow whose unused on_user_turn fallback requires cancel_token."""

    def __init__(self) -> None:
        self.fallback_calls = 0

    async def on_user_turn(self, text: str, *, cancel_token) -> str:
        self.fallback_calls += 1
        return f"fallback: {text}"

    async def on_user_turn_streaming(self, text: str) -> AsyncIterator[str]:
        for word in text.split():
            yield word + " "


class _NoOnUserTurn:
    """Invalid workflow — no on_user_turn."""


# ── Tests ────────────────────────────────────────────────────────


class TestShallowMode:
    """AC2.6e — shallow mode."""

    def test_detected_as_shallow(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowWorkflow())
        assert not bridge.deep_mode

    def test_required_cancel_token_without_recorder_rejected_at_construction(self):
        """Shallow mode calls on_user_turn(text) only, so a required cancel_token
        used to fail every turn with TypeError; construction now fails instead."""
        with pytest.raises(BridgeInputError, match="cancel_token.*only in deep mode"):
            GenericWorkflowBridge(workflow=_ShallowRequiredCancelTokenWorkflow())

    @pytest.mark.asyncio
    async def test_streaming_workflow_may_keep_required_cancel_token_fallback(self):
        """Shallow mode calls on_user_turn_streaming and never on_user_turn, so a
        required cancel_token on the unused fallback must not be rejected."""
        workflow = _StreamingWithRequiredCancelTokenFallback()
        bridge = GenericWorkflowBridge(workflow=workflow)
        assert not bridge.deep_mode

        events = [
            ev
            async for ev in bridge.invoke(AgentTurnInput.from_text("hello world"), make_recorder())
        ]

        done = [e for e in events if e.kind == "done"]
        assert len(done) == 1
        assert done[0].text.strip() == "hello world"
        assert workflow.fallback_calls == 0

    @pytest.mark.asyncio
    async def test_invoke_yields_text(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowWorkflow())
        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), rec):
            events.append(ev)

        text_events = [e for e in events if e.kind == "text_delta"]
        done_events = [e for e in events if e.kind == "done"]
        assert len(text_events) >= 1
        assert len(done_events) == 1
        assert "hi" in done_events[0].text

    @pytest.mark.asyncio
    async def test_invoke_streaming_variant(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowStreamingWorkflow())
        rec = make_recorder()
        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hello world"), rec):
            events.append(ev)
        text_events = [e for e in events if e.kind == "text_delta"]
        assert len(text_events) >= 2  # "hello " and "world "

    @pytest.mark.asyncio
    async def test_journal_has_workflow_node_cursor(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowWorkflow())
        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)
        async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), rec):
            pass

        records = journal.read()
        names = [r.name for r in records]
        assert "unit_entered" in names
        assert "unit_exited" in names


class TestDeepMode:
    """AC2.6f — deep mode."""

    def test_detected_as_deep(self):
        bridge = GenericWorkflowBridge(workflow=_DeepWorkflow())
        assert bridge.deep_mode

    @pytest.mark.asyncio
    async def test_invoke_passes_recorder(self):
        bridge = GenericWorkflowBridge(workflow=_DeepWorkflow())
        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)

        events = []
        async for ev in bridge.invoke(AgentTurnInput.from_text("hi"), rec):
            events.append(ev)

        text_events = [e for e in events if e.kind == "text_delta"]
        assert len(text_events) >= 1

        # Deep mode records should be in the journal.
        records = journal.read()
        names = [r.name for r in records]
        assert "unit_entered" in names  # outer workflow + classifier
        assert "tool_phase_changed" in names

    @pytest.mark.asyncio
    async def test_the_steps_of_a_workflow_are_in_the_journal_of_its_session(self):
        session = make_text_session(GenericWorkflowBridge(workflow=_DeepWorkflow()))
        async with session:
            assert await session.send_text("hello") == "Deep: hello"

        steps = [
            (record.name, record.data.get("unit_id"))
            for record in session.journal.slice(kind=JournalRecordKind.FRAMEWORK_TRANSITION)
        ]
        assert ("unit_entered", "classifier") in steps
        assert ("unit_exited", "classifier") in steps


class TestInterruption:
    """AC2A.7b — ShallowModeInterruptionError."""

    def test_shallow_without_apply_raises(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowWorkflow())
        with pytest.raises(ShallowModeInterruptionError, match="shallow mode"):
            bridge.apply_interruption("hello")

    def test_shallow_with_explicit_opt_in(self):
        bridge = GenericWorkflowBridge(workflow=_InterruptibleShallowWorkflow())
        # Should not raise.
        bridge.apply_interruption("hello")

    def test_deep_without_apply_does_not_raise(self):
        bridge = GenericWorkflowBridge(workflow=_DeepWorkflow())
        # Should not raise — falls back to cancel_token.
        bridge.apply_interruption("hello")

    def test_note_reaches_a_hook_that_takes_one(self):
        calls: list[tuple[str, str | None]] = []

        class _NoteWorkflow(_ShallowWorkflow):
            def apply_interruption(self, delivered_text: str, note: str | None = None) -> None:
                calls.append((delivered_text, note))

        GenericWorkflowBridge(_NoteWorkflow()).apply_interruption("heard", note="interrupted")

        assert calls == [("heard", "interrupted")]

    def test_note_leaves_a_hook_without_a_note_parameter_alone(self):
        """Calling it would truncate a reply that note mode keeps as it is."""
        calls: list[str] = []

        class _TruncateOnlyWorkflow(_ShallowWorkflow):
            def apply_interruption(self, delivered_text: str) -> None:
                calls.append(delivered_text)

        bridge = GenericWorkflowBridge(_TruncateOnlyWorkflow())
        bridge.apply_interruption("heard", note="interrupted")

        assert calls == []

    def test_state_snapshot_artifact_bytes_scrub_secret_keys_and_values(self):
        class _SecretSnapshotWorkflow(_InterruptibleShallowWorkflow):
            def snapshot_state(self):
                return {
                    "authorization": "Bearer top-level-secret",
                    "config": {"api_key": "sk-nested-secret-value", "safe": "preserved"},
                    "metadata": {"label": "sk-abcdefghijklmnop"},
                }

        journal = InMemoryRingBuffer(capacity=1000)
        store = InMemoryArtifactStore()
        recorder = JournalAgentRecorder(
            journal=journal,
            artifact_store=store,
            context=RecorderContext(run_id="r1", session_id="s1", turn_id="t1"),
        )

        bridge = GenericWorkflowBridge(_SecretSnapshotWorkflow())
        bridge.apply_interruption("hello", recorder=recorder)

        refs = [
            record.output_ref
            for record in journal.read()
            if record.name == "state_snapshot" and record.output_ref
        ]
        assert refs
        payload = b"".join(store.get(ref) or b"" for ref in refs)
        assert b"top-level-secret" not in payload
        assert b"sk-nested-secret-value" not in payload
        assert b"sk-abcdefghijklmnop" not in payload
        assert b"preserved" in payload
        assert b"[REDACTED_SECRET]" in payload

    def test_dict_fallback_drops_concatenated_lowercase_credential_names(self):
        class _CredentialAttrWorkflow:
            """No ``snapshot_state``: forces the ``__dict__`` fallback."""

            def __init__(self) -> None:
                self.authtoken = "2fj9xkq-plain-shaped-value"
                self.apisecret = "another-plain-shaped-value"
                self.mode = "screening"

            async def on_user_turn(self, text: str) -> str:
                return text

        bridge = GenericWorkflowBridge(workflow=_CredentialAttrWorkflow())

        payload = bridge._serialize_framework_state()

        assert b"2fj9xkq-plain-shaped-value" not in payload
        assert b"another-plain-shaped-value" not in payload
        assert b"authtoken" not in payload
        assert b"apisecret" not in payload
        assert b"screening" in payload


class TestConstruction:
    def test_no_on_user_turn_raises(self):
        with pytest.raises(BridgeInputError, match="on_user_turn"):
            GenericWorkflowBridge(workflow=_NoOnUserTurn())

    def test_custom_display_name(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowWorkflow(), display_name="MyWorkflow")
        snap = bridge.snapshot_state()
        assert snap.fields["display_name"] == "MyWorkflow"

    def test_reset_delegates(self):
        class _Resettable:
            reset_called = False

            async def on_user_turn(self, text: str) -> str:
                return text

            def reset(self):
                self.reset_called = True

        w = _Resettable()
        bridge = GenericWorkflowBridge(workflow=w)
        bridge.reset()
        assert w.reset_called


class _SlowStreamingWorkflow:
    """Shallow streaming workflow that blocks until cancelled."""

    async def on_user_turn(self, text: str) -> str:
        return f"Echo: {text}"

    async def on_user_turn_streaming(self, text: str) -> AsyncIterator[str]:
        yield "first "
        await asyncio.Event().wait()
        yield "never"


class _ClosableAsyncIterator:
    """Non-generator iterator used to enforce the advertised bridge contract."""

    def __init__(self) -> None:
        self.closed = False
        self._first = True

    def __aiter__(self) -> _ClosableAsyncIterator:
        return self

    async def __anext__(self) -> str:
        if self._first:
            self._first = False
            return "first "
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _ShallowIteratorWorkflow:
    def __init__(self) -> None:
        self.stream = _ClosableAsyncIterator()

    def on_user_turn(self, _text: str) -> AsyncIterator[str]:
        return self.stream


class _DeepIteratorWorkflow:
    def __init__(self) -> None:
        self.stream = _ClosableAsyncIterator()

    def on_user_turn(
        self,
        _text: str,
        *,
        recorder: JournalAgentRecorder | None = None,
        cancel_token=None,
    ) -> AsyncIterator[str]:
        return self.stream


class TestStreamingStructuredOutput:
    """Finding 2 — streaming shallow mode leaves structured_output as None.

    Streamed chunks are inherently unstructured text. Emitting the joined
    text as ``structured_output`` would merely duplicate the ``done`` event's
    ``text`` field (and could surface a partial value on barge-in cancel), so
    the bridge leaves it ``None`` — matching deep-mode streaming.
    """

    @pytest.mark.asyncio
    async def test_streaming_variant_leaves_structured_output_none(self):
        bridge = GenericWorkflowBridge(workflow=_ShallowStreamingWorkflow())
        rec = make_recorder()
        done = None
        text = ""
        async for ev in bridge.invoke(AgentTurnInput.from_text("hello world"), rec):
            if ev.kind == "text_delta":
                text += ev.text
            elif ev.kind == "done":
                done = ev
        assert done is not None
        # Streaming chunks are unstructured: text is delivered but
        # structured_output stays None rather than duplicating the text.
        assert text == "hello world "
        assert done.text == "hello world "
        assert done.structured_output is None


class TestCursorCleanupOnCancel:
    """Finding 1 — cursor stack stays balanced on GeneratorExit/cancel."""

    @pytest.mark.asyncio
    async def test_shallow_streaming_aclose_balances_cursor(self):
        bridge = GenericWorkflowBridge(workflow=_SlowStreamingWorkflow())
        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)
        gen = bridge.invoke(AgentTurnInput.from_text("hi"), rec)
        # Consume the first chunk, then abort mid-stream (barge-in / timeout).
        first = await gen.__anext__()
        assert first.kind == "text_delta"
        await gen.aclose()
        # The workflow cursor must have been closed despite the
        # GeneratorExit injected by aclose(), leaving a balanced stack.
        assert rec._open_cursors == []
        names = [r.name for r in journal.read()]
        assert names.count("unit_entered") == names.count("unit_exited")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("workflow_type", [_ShallowIteratorWorkflow, _DeepIteratorWorkflow])
    async def test_aclose_propagates_to_non_generator_async_iterator(self, workflow_type):
        workflow = workflow_type()
        bridge = GenericWorkflowBridge(workflow)
        stream = bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder())

        first = await anext(stream)
        assert first.kind == "text_delta"
        assert first.text == "first "
        await stream.aclose()

        assert workflow.stream.closed
