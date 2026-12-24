"""AC2.2: Protocol types and construction errors."""

from __future__ import annotations

import pytest

from easycat.integrations.agents._text_stream import AgentTextStream
from easycat.integrations.agents.base import (
    AgentBridgeEvent,
    AgentTurnInput,
    BridgeInputError,
    CancellationMode,
    CommitRule,
    ExecutionCursor,
    FrameworkStateSnapshot,
    RecorderContext,
    ShallowModeInterruptionError,
    UnitKind,
)


class TestProtocolTypes:
    """AC2.2 — all protocol types importable and constructible."""

    def test_execution_cursor(self):
        c = ExecutionCursor(
            unit_id="u1",
            unit_kind=UnitKind.AGENT,
            display_name="TestAgent",
        )
        assert c.unit_id == "u1"
        assert c.committable is False

    def test_cursor_with_committable(self):
        c = ExecutionCursor(unit_id="u1", unit_kind=UnitKind.AGENT)
        c2 = c.with_committable(True)
        assert c.committable is False
        assert c2.committable is True
        assert c.unit_id == c2.unit_id

    def test_agent_turn_input_from_text(self):
        inp = AgentTurnInput.from_text("hello", turn_id="t1")
        assert inp.text == "hello"
        assert inp.turn_id == "t1"
        assert inp.context == []

    def test_agent_turn_input_with_context(self):
        ctx = [{"role": "user", "content": "prior"}]
        inp = AgentTurnInput.from_text("hello", context=ctx)
        assert len(inp.context) == 1

    def test_agent_bridge_event(self):
        e = AgentBridgeEvent(kind="text_delta", text="hi")
        assert e.kind == "text_delta"
        assert e.text == "hi"

    def test_agent_bridge_text_replacement(self):
        event = AgentBridgeEvent(kind="text_replace", text="correct", part_index=1)

        assert event.part_index == 1

    def test_agent_bridge_text_replacement_requires_an_index(self):
        with pytest.raises(ValueError, match="non-negative part_index"):
            AgentBridgeEvent(kind="text_replace", text="correct")

    def test_agent_text_stream_replaces_indexed_parts_in_response_order(self):
        stream = AgentTextStream()
        stream.apply(AgentBridgeEvent(kind="text_replace", text="later", part_index=4))
        stream.apply(AgentBridgeEvent(kind="text_replace", text="first ", part_index=1))
        stream.apply(AgentBridgeEvent(kind="text_delta", text="done", part_index=4))
        update = stream.apply(
            AgentBridgeEvent(kind="text_replace", text="corrected", part_index=4)
        )

        assert update is not None
        assert update.text == "first corrected"

    def test_agent_text_stream_rejects_mixed_flat_and_indexed_events(self):
        stream = AgentTextStream()
        stream.apply(AgentBridgeEvent(kind="text_delta", text="flat"))

        with pytest.raises(ValueError, match="cannot mix"):
            stream.apply(AgentBridgeEvent(kind="text_replace", text="indexed", part_index=0))

    def test_framework_state_snapshot(self):
        s = FrameworkStateSnapshot(
            fields={"agent": "TestAgent"},
            kind="test",
        )
        assert s.fields["agent"] == "TestAgent"
        assert s.state_ref is None

    def test_recorder_context(self):
        ctx = RecorderContext(
            run_id="r1",
            session_id="s1",
            turn_id="t1",
            mcp_servers=("stdio://foo",),
        )
        assert ctx.mcp_servers == ("stdio://foo",)

    def test_cancellation_mode_enum(self):
        assert CancellationMode.IMMEDIATE_STOP.value == "immediate_stop"
        assert CancellationMode.DRAIN_CURRENT_UNIT.value == "drain_current_unit"
        assert CancellationMode.DRAIN_TO_COMMIT_POINT.value == "drain_to_commit_point"

    def test_commit_rule_enum(self):
        assert CommitRule.BETWEEN_PHASES.value == "between_phases"
        assert CommitRule.BETWEEN_TURNS.value == "between_turns"

    def test_unit_kind_enum(self):
        assert UnitKind.AGENT.value == "agent"
        assert UnitKind.WORKFLOW_NODE.value == "workflow_node"
        assert UnitKind.TOOL_CALL.value == "tool_call"


class TestErrorClasses:
    def test_bridge_input_error(self):
        with pytest.raises(BridgeInputError):
            raise BridgeInputError("test")

    def test_shallow_mode_interruption_error(self):
        with pytest.raises(ShallowModeInterruptionError):
            raise ShallowModeInterruptionError("test")
