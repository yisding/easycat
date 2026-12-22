"""Process-local scheduling for crash-journal sweeps.

:mod:`easycat.runtime.crash_sweep` owns the scan itself. This module decides when
to run it, so opening a journal does not pay for an O(n) scan every time.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from easycat.runtime.crash_sweep import sweep_crashed_journals

logger = logging.getLogger(__name__)

_CRASH_SWEEP_INTERVAL_SECONDS = 60.0
_CRASH_SWEEP_RETRY_SECONDS = 1.0
_CRASH_SWEEP_MAX_ROOTS = 128
_CRASH_SWEEP_STATE_LOCK = threading.Lock()


@dataclass
class _CrashSweepState:
    lock: threading.Lock
    last_success: float | None = None
    timer: threading.Timer | None = None


_CRASH_SWEEP_STATES: OrderedDict[Path, _CrashSweepState] = OrderedDict()


def _crash_sweep_key(root: Path) -> Path:
    return root.absolute()


def _reset_crash_sweep_state_after_fork() -> None:
    global _CRASH_SWEEP_STATE_LOCK, _CRASH_SWEEP_STATES
    _CRASH_SWEEP_STATE_LOCK = threading.Lock()
    _CRASH_SWEEP_STATES = OrderedDict()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_crash_sweep_state_after_fork)


def _clear_crash_sweep_states() -> None:
    """Cancel scheduled scans and clear process-local coordination state."""
    with _CRASH_SWEEP_STATE_LOCK:
        states = list(_CRASH_SWEEP_STATES.values())
        _CRASH_SWEEP_STATES.clear()
    for state in states:
        if state.timer is not None:
            state.timer.cancel()


def _crash_sweep_state(root_key: Path) -> _CrashSweepState:
    with _CRASH_SWEEP_STATE_LOCK:
        state = _CRASH_SWEEP_STATES.get(root_key)
        if state is None:
            state = _CrashSweepState(lock=threading.Lock())
            _CRASH_SWEEP_STATES[root_key] = state
        else:
            _CRASH_SWEEP_STATES.move_to_end(root_key)

        while len(_CRASH_SWEEP_STATES) > _CRASH_SWEEP_MAX_ROOTS:
            old_key, old_state = next(iter(_CRASH_SWEEP_STATES.items()))
            if old_state.timer is not None:
                old_state.timer.cancel()
            del _CRASH_SWEEP_STATES[old_key]
        return state


def _schedule_crash_sweep(root_key: Path, state: _CrashSweepState, delay: float) -> None:
    if state.timer is not None:
        return
    timer = threading.Timer(
        max(0.0, delay),
        _run_scheduled_crash_sweep,
        args=(root_key, state),
    )
    timer.daemon = True
    state.timer = timer
    timer.start()


def _run_scheduled_crash_sweep(root_key: Path, state: _CrashSweepState) -> None:
    with _CRASH_SWEEP_STATE_LOCK:
        if _CRASH_SWEEP_STATES.get(root_key) is not state:
            return
    with state.lock:
        state.timer = None
        _run_crash_sweep(root_key, state, skip=None)


def _run_crash_sweep(root: Path, state: _CrashSweepState, *, skip: Path | None) -> None:
    try:
        sweep_crashed_journals(root, skip=skip)
    except (OSError, sqlite3.DatabaseError):
        logger.debug("Crash-journal sweep failed", exc_info=True)
        _schedule_crash_sweep(root, state, _CRASH_SWEEP_RETRY_SECONDS)
        return

    state.last_success = time.monotonic()
    _schedule_crash_sweep(root, state, _CRASH_SWEEP_INTERVAL_SECONDS)


def _sweep_crashed_journals_if_due(root: Path, *, skip: Path) -> None:
    """Periodically scan *root* without putting an O(n) scan on every open."""
    root_key = _crash_sweep_key(root)
    state = _crash_sweep_state(root_key)
    with state.lock:
        now = time.monotonic()
        elapsed = None if state.last_success is None else now - state.last_success
        if elapsed is not None and 0 <= elapsed < _CRASH_SWEEP_INTERVAL_SECONDS:
            _schedule_crash_sweep(
                root_key,
                state,
                _CRASH_SWEEP_INTERVAL_SECONDS - elapsed,
            )
            return
        if state.timer is not None:
            state.timer.cancel()
            state.timer = None
        _run_crash_sweep(root_key, state, skip=skip)
