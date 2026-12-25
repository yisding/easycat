"""What several test files of the journal need."""

from __future__ import annotations

from easycat.journal import _crash_sweep_schedule as schedule


def forget_sweeps() -> None:
    """Act like a new process, which has not looked for crashed journals yet."""
    for state in schedule._CRASH_SWEEP_STATES.values():
        if state.timer is not None:
            state.timer.cancel()
    schedule._CRASH_SWEEP_STATES.clear()
