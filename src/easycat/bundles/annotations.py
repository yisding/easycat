"""What a reviewer says about the turns of a saved call: pass or fail, a score and a note.

A bundle is never changed. The annotations are in a JSON file next to it,
``<bundle>.annotations.json``, which maps each turn id to its record.
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from easycat._internal.file_lock import locked_file
from easycat._internal.private_files import replace_file

# ``debugger/static/index.html`` has the same list, and a test compares the two.
FAILURE_TYPES: tuple[str, ...] = (
    "asr_error",
    "barge_in_miss",
    "tts_cutoff",
    "wrong_tool",
    "hallucination",
    "self_echo",
)

SCHEMA_VERSION = 1

# Every save reads and writes the whole file, so nothing in it may grow without end.
_MAX_NOTES_LEN = 4000
MAX_ANNOTATIONS = 1000
MAX_SIDECAR_BYTES = 5 * 1024 * 1024

_SCORE_MIN = 1
_SCORE_MAX = 5


class AnnotationError(ValueError):
    """Raised when an :class:`Annotation` field fails validation."""


@dataclass
class Annotation:
    """One reviewer verdict about a single turn.

    ``passed`` is a tri-state: ``True`` (pass), ``False`` (fail), or
    ``None`` (no verdict yet).  ``failure_type`` must be one of
    :data:`FAILURE_TYPES` or ``None``; ``score`` is ``1..5`` or ``None``;
    ``notes`` is free text capped at 4000 chars.
    """

    turn_id: str
    passed: bool | None = None
    failure_type: str | None = None
    score: int | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.turn_id, str) or not self.turn_id:
            raise AnnotationError("turn_id must be a non-empty string")
        if self.passed is not None and not isinstance(self.passed, bool):
            raise AnnotationError("passed must be a bool or None")
        if self.failure_type is not None and self.failure_type not in FAILURE_TYPES:
            raise AnnotationError(
                f"failure_type must be one of {FAILURE_TYPES} or None, got {self.failure_type!r}"
            )
        if self.score is not None:
            # ``bool`` is an ``int`` subclass; reject it explicitly so a
            # stray ``True`` can't masquerade as a score of 1.
            if isinstance(self.score, bool) or not isinstance(self.score, int):
                raise AnnotationError("score must be an int or None")
            if not (_SCORE_MIN <= self.score <= _SCORE_MAX):
                raise AnnotationError(
                    f"score must be between {_SCORE_MIN} and {_SCORE_MAX}, got {self.score}"
                )
        if not isinstance(self.notes, str):
            raise AnnotationError("notes must be a string")
        if len(self.notes) > _MAX_NOTES_LEN:
            raise AnnotationError(f"notes must be at most {_MAX_NOTES_LEN} characters")

    def to_record(self) -> dict[str, Any]:
        """Project to the on-disk per-turn record (without ``updated_at``)."""
        return {
            "passed": self.passed,
            "failure_type": self.failure_type,
            "score": self.score,
            "notes": self.notes,
        }


def sidecar_path(bundle_path: str | Path) -> Path:
    """Return the file for the annotations of *bundle_path*, next to it."""
    path = Path(bundle_path)
    return path.with_name(path.name + ".annotations.json")


def _read_sidecar(path: Path) -> bytes:
    """Read the file, or return nothing when it is missing, too large or not a file."""
    # A pipe at this path must not block the debugger, so do not wait when opening it.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return b""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return b""
        with os.fdopen(fd, "rb", closefd=False) as sidecar:
            data = sidecar.read(MAX_SIDECAR_BYTES + 1)
    finally:
        os.close(fd)
    return data if len(data) <= MAX_SIDECAR_BYTES else b""


def load_annotations(bundle_path: str | Path) -> dict[str, dict[str, Any]]:
    """Return the record of each annotated turn, by its turn id.

    A file that cannot be used counts as no annotations, because a debugger must open the
    bundle anyway. That includes a file with more turns than :func:`save_annotation` writes.
    """
    try:
        payload = json.loads(_read_sidecar(sidecar_path(bundle_path)))
    except (ValueError, RecursionError):
        return {}
    annotations = payload.get("annotations") if isinstance(payload, dict) else None
    if not isinstance(annotations, dict) or len(annotations) > MAX_ANNOTATIONS:
        return {}
    return {turn_id: record for turn_id, record in annotations.items() if isinstance(record, dict)}


def save_annotation(
    bundle_path: str | Path,
    annotation: Annotation,
    *,
    allowed_turn_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Persist *annotation* into the sidecar, returning its stored record.

    The record of the same turn is replaced and gets a new ``updated_at``, and the other
    turns stay. Never touches the bundle or its journal.
    """
    if allowed_turn_ids is not None and annotation.turn_id not in allowed_turn_ids:
        raise AnnotationError(f"turn_id does not exist in bundle: {annotation.turn_id!r}")

    path = sidecar_path(bundle_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(path.name + ".lock")):
        existing = load_annotations(bundle_path)
        is_new_turn = annotation.turn_id not in existing
        if is_new_turn and len(existing) >= MAX_ANNOTATIONS:
            raise AnnotationError(f"annotation sidecar is limited to {MAX_ANNOTATIONS} turns")
        record = annotation.to_record()
        record["updated_at"] = datetime.now(UTC).isoformat()
        existing[annotation.turn_id] = record
        payload = {"schema_version": SCHEMA_VERSION, "annotations": existing}
        serialized = json.dumps(payload, indent=2)
        if len(serialized.encode("utf-8")) > MAX_SIDECAR_BYTES:
            raise AnnotationError(f"annotation sidecar is limited to {MAX_SIDECAR_BYTES} bytes")

        with replace_file(path) as temporary:
            temporary.write_text(serialized, encoding="utf-8")
    return record
