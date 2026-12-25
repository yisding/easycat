"""What a journal record looks like, and the names that more than one module reads."""

from __future__ import annotations

import enum
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

# The names of records that the debugger or the reports look for.
STAGE_START_RECORD_NAME = "stage_start"
STAGE_COMPLETE_RECORD_NAME = "stage_complete"
STT_FINAL_RECORD_NAME = "stt_final"
AGENT_REQUEST_STARTED_RECORD_NAME = "agent_request_started"
AGENT_DELTA_RECORD_NAME = "agent_delta"
AGENT_FINAL_RECORD_NAME = "agent_final"
TTS_FRAME_RECORD_NAME = "tts_frame"
BOT_STARTED_SPEAKING_RECORD_NAME = "bot_started_speaking"
VAD_START_SPEAKING_RECORD_NAME = "vad_start_speaking"
BOT_STOPPED_SPEAKING_RECORD_NAME = "bot_stopped_speaking"
PLAYBACK_MARK_ACK_RECORD_NAME = "playback_mark_ack"
INTERRUPTION_RECORD_NAME = "interruption"
CALL_ENDED_RECORD_NAME = "call_ended"

# The ``turn_id`` of records outside of any turn, such as those of the greeting.
NO_TURN_ID = "no-turn"

# What the bot played, as the echo canceller got it.
AEC_REFERENCE_FRAME_NAME = "aec_reference_frame"


class JournalRecordKind(enum.Enum):
    """What sort of record it is."""

    EVENT = "event"
    METRIC = "metric"
    CONTROL = "control"  # what bent the normal flow (interruption, degraded transport, ...)
    FRAMEWORK_TRANSITION = "framework_transition"  # agent bridge boundaries
    DEGRADED = "degraded"  # journal health
    RECOVERY = "recovery"  # crash recovery markers


@dataclass(frozen=True)
class TimingInfo:
    """When a record was made, on three clocks."""

    wall_ns: int = 0  # time.time_ns()
    mono_ns: int = 0  # time.monotonic_ns()
    cpu_ns: int = 0  # time.process_time_ns() — CPU time spent in process

    @staticmethod
    def now() -> TimingInfo:
        return TimingInfo(
            wall_ns=time.time_ns(),
            mono_ns=time.monotonic_ns(),
            cpu_ns=time.process_time_ns(),
        )


@dataclass(frozen=True)
class ErrorInfo:
    """What a record keeps of an exception."""

    type: str = ""
    message: str = ""
    traceback: str | None = None
    notes: str | None = None  # additional context (e.g. retry count, affected stage)
    children: tuple[ErrorInfo, ...] = ()

    @staticmethod
    def from_exception(exc: BaseException, *, notes: str | None = None) -> ErrorInfo:
        """Copy what matters from *exc*.

        Frames of other packages become one line that says how many there were, except those of
        EasyCat. ``notes`` also gets the notes of the exception itself.
        """
        import traceback as tb_mod

        raw_lines = tb_mod.format_exception(type(exc), exc, exc.__traceback__)
        combined_notes = _combine_error_notes(notes, exc)

        return ErrorInfo(
            type=type(exc).__qualname__,
            message=str(exc),
            traceback=_collapse_third_party_frames("".join(raw_lines)),
            notes=combined_notes,
            children=_exception_children(exc),
        )


# One frame is several lines: ``File "...", line N, in f``, and below it the source, further to
# the right. For an exception group, each line also starts with ``| ``.
_TRACEBACK_GUTTER = re.compile(r"[ \t]*\|[ \t]?")
_TRACEBACK_FILE_HEADER = re.compile(r'File "(?P<path>.*)", line \d+')
# Only the traceback of an exception group has such a line. Without one, a ``|`` at the start of
# a line is source code, such as ``| None``.
_TRACEBACK_GROUP_SEPARATOR = re.compile(r"^[ \t]*\+-+", re.MULTILINE)

# An installed EasyCat is in ``site-packages`` too, but its frames must stay.
_EASYCAT_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _is_third_party_path(path: str) -> bool:
    """Return ``True`` for a dependency frame, excluding EasyCat's own package."""
    if "site-packages" not in path:
        return False
    normalized = os.path.normpath(path)
    return not (
        normalized == _EASYCAT_PACKAGE_ROOT
        or normalized.startswith(_EASYCAT_PACKAGE_ROOT + os.sep)
    )


def _split_traceback_gutter(line: str) -> tuple[str, str]:
    """Split a ``BaseExceptionGroup`` ``| `` gutter prefix off a traceback line."""
    match = _TRACEBACK_GUTTER.match(line)
    if match is None:
        return "", line
    return match.group(), line[match.end() :]


def _collapse_third_party_frames(text: str) -> str:
    """Fold runs of consecutive third-party frames into one summary marker."""
    collapsed: list[str] = []
    skip_run = 0
    skip_gutter = ""
    skip_indent = -1
    has_gutter = _TRACEBACK_GROUP_SEPARATOR.search(text) is not None

    def flush() -> None:
        nonlocal skip_run, skip_indent
        if skip_run:
            collapsed.append(f"{skip_gutter}  ...{skip_run} third-party frame(s)...\n")
            skip_run = 0
        skip_indent = -1

    for line in text.splitlines(keepends=True):
        gutter, rest = _split_traceback_gutter(line) if has_gutter else ("", line)
        body = rest.rstrip("\r\n")
        content = body.lstrip(" \t")
        indent = len(body) - len(content)

        header = _TRACEBACK_FILE_HEADER.match(content)
        if header is not None:
            if _is_third_party_path(header["path"]):
                if not skip_run:
                    skip_gutter = gutter
                skip_run += 1
                skip_indent = indent
                continue
            flush()
            collapsed.append(line)
            continue

        is_continuation = (
            skip_indent >= 0 and indent > skip_indent and bool(content) and content[0] != "+"
        )
        if is_continuation:
            continue
        flush()
        collapsed.append(line)

    flush()
    return "".join(collapsed)


def _combine_error_notes(notes: str | None, exc: BaseException) -> str | None:
    combined: list[str] = []
    if notes:
        combined.append(notes)
    combined.extend(_exception_notes(exc))
    return "\n".join(combined) or None


def _exception_notes(exc: BaseException) -> list[str]:
    notes: list[str] = []
    exception_notes = getattr(exc, "__notes__", None)
    if isinstance(exception_notes, list):
        notes.extend(str(note) for note in exception_notes if note)
    if isinstance(exc, BaseExceptionGroup):
        for child in exc.exceptions:
            notes.extend(_exception_notes(child))
    return notes


def _exception_children(exc: BaseException) -> tuple[ErrorInfo, ...]:
    if not isinstance(exc, BaseExceptionGroup):
        return ()
    return tuple(ErrorInfo.from_exception(child) for child in exc.exceptions)


@dataclass(frozen=True)
class JournalRecord:
    """One thing that happened in a session."""

    sequence: int
    session_id: str
    kind: JournalRecordKind = JournalRecordKind.EVENT
    name: str = ""
    timing: TimingInfo = field(default_factory=TimingInfo)
    turn_id: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    error: ErrorInfo | None = None
    input_ref: str | None = None
    output_ref: str | None = None


@dataclass(frozen=True)
class RecoveredSessionMarker(JournalRecord):
    """Number 0 in the journal of a session whose earlier run crashed.

    The two fields are also in ``data``, because the database has no columns for them.
    """

    kind: JournalRecordKind = JournalRecordKind.RECOVERY
    name: str = "recovered_session"
    recovered_record_count: int = 0
    original_session_id: str = ""


@dataclass(frozen=True)
class BufferOverflow(JournalRecord):
    """Stands for records that a journal in memory has dropped."""

    kind: JournalRecordKind = JournalRecordKind.CONTROL
    name: str = "buffer_overflow"


@dataclass(frozen=True)
class JournalDegraded(JournalRecord):
    """Says that records are missing, because one could not be written."""

    kind: JournalRecordKind = JournalRecordKind.DEGRADED
    name: str = "journal_degraded"

    @classmethod
    def from_exception(cls, session_id: str, exc: Exception) -> JournalDegraded:
        """Return the marker for a write that failed with *exc*.

        Its number is -1, so it uses up no number of a real record. ``read()`` and ``follow()``
        start at 0 and do not return it: readers ask ``degraded``, and ``read(start=-1)`` shows
        why.
        """
        return cls(
            sequence=-1,
            session_id=session_id,
            timing=TimingInfo.now(),
            data={"error_type": type(exc).__name__, "error_message": str(exc)},
        )
