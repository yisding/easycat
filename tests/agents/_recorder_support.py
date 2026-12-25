"""Turns and recorders for the tests of the agent bridges."""

from __future__ import annotations

from easycat.agents.base import AgentBridge, AgentBridgeEvent, AgentTurnInput, RecorderContext
from easycat.agents.recorder import JournalAgentRecorder
from easycat.cancel import CancelToken
from easycat.journal import InMemoryRingBuffer
from easycat.testing import RecordingAgentRecorder


def make_recorder(
    journal: InMemoryRingBuffer | None = None,
    *,
    session_id: str = "s1",
    mcp_servers: tuple[str, ...] = (),
) -> JournalAgentRecorder:
    """Return a recorder for turn ``t1``, writing to *journal* or a private one."""
    return JournalAgentRecorder(
        journal=journal or InMemoryRingBuffer(capacity=1000),
        artifact_store=None,
        context=RecorderContext(
            run_id="r1", session_id=session_id, turn_id="t1", mcp_servers=mcp_servers
        ),
    )


async def take_turn(
    bridge: AgentBridge, text: str, cancel_token: CancelToken | None = None
) -> list[AgentBridgeEvent]:
    """Say *text* to *bridge*, and return its events."""
    turn = AgentTurnInput.from_text(text)
    return [event async for event in bridge.invoke(turn, make_recorder(), cancel_token)]


def recorder_cursor_ids(
    recorder: RecordingAgentRecorder,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return the unit ids *recorder* saw entered and exited."""
    entered = tuple(
        record[1][0].unit_id for record in recorder.records if record[0] == "unit_entered"
    )
    exited = tuple(
        record[1][0].unit_id for record in recorder.records if record[0] == "unit_exited"
    )
    return entered, exited
