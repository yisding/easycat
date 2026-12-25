"""Recorder construction and inspection shared by the agent bridge tests."""

from __future__ import annotations

from easycat.agents.base import RecorderContext
from easycat.agents.recorder import JournalAgentRecorder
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
