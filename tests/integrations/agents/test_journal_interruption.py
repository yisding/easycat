"""The journal records that every bridge writes around an interruption."""

from __future__ import annotations

import pytest

from easycat.integrations.agents import journal_interruption
from easycat.testing import RecordingAgentRecorder


def _interrupt(recorder: RecordingAgentRecorder | None, change) -> bool:
    return journal_interruption(
        recorder,
        kind="interrupt_truncate",
        state_ref="demo-1",
        serialize_state=lambda: b"{}",
        change=change,
    )


def test_records_surround_the_change() -> None:
    recorder = RecordingAgentRecorder()
    journaled_before_change: list[str] = []

    changed = _interrupt(recorder, lambda: journaled_before_change.extend(recorder.kinds()))

    assert changed is True
    assert journaled_before_change == ["state_snapshot", "state_committed"]
    assert recorder.kinds() == [
        "state_snapshot",
        "state_committed",
        "state_snapshot",
        "cancellation_boundary",
    ]
    assert recorder.records[0][1] == ("demo-1-pre",)
    assert recorder.records[2][1] == ("demo-1-post",)
    assert recorder.records[3][2] == {"reason": "interrupt_truncate"}


def test_a_failed_change_is_journaled_and_raised() -> None:
    recorder = RecordingAgentRecorder()

    def _fail() -> None:
        raise ValueError("cannot rewrite")

    with pytest.raises(ValueError, match="cannot rewrite"):
        _interrupt(recorder, _fail)

    assert recorder.kinds() == [
        "state_snapshot",
        "state_committed",
        "interruption_apply_failed",
    ]


def test_the_change_runs_without_a_recorder() -> None:
    applied: list[bool] = []

    assert _interrupt(None, lambda: applied.append(True)) is True
    assert applied == [True]
