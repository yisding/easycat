"""AC2.2: Protocol types and construction errors."""

from __future__ import annotations

import pytest

from easycat.agents.base import (
    AgentBridgeEvent,
    ExecutionCursor,
    UnitKind,
)
from easycat.agents.text_stream import AgentTextStream


class TestProtocolTypes:
    """AC2.2 — all protocol types importable and constructible."""

    def test_cursor_with_committable(self):
        c = ExecutionCursor(unit_id="u1", unit_kind=UnitKind.AGENT)
        c2 = c.with_committable(True)
        assert c.committable is False
        assert c2.committable is True
        assert c.unit_id == c2.unit_id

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
