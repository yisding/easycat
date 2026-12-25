"""What a command may print of a journal record.

``grep``, ``tail`` and ``export`` promise output that you can paste into a bug report: no
secrets, and nothing that was said. ``show`` prints the conversation.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from easycat.bundles.turn_timeline import record_wall_ns
from easycat.redaction import REDACTED_TRANSCRIPT, redact_text, redact_value

# The keys of a record's ``data`` that hold what was said, or what a tool or the
# agent answered. ``easycat.redaction`` keeps them, because a bundle needs its words
# to be replayable. Printed output hides them whole.
WORD_KEYS = frozenset(
    {
        "delta",
        "input",
        "markers",
        "note",
        "original_text",
        "prepared_text",
        "response",
        "result",
        "stripped_text",
        "structured_output",
        "text",
        "text_spoken",
        "transcript_text",
    }
)


def without_words(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return what ``grep`` and ``tail`` print of ``record``.

    An error keeps its type and its message, because that is what people search for.
    """
    shown = redact_value(
        {
            "sequence": record.get("sequence"),
            "wall_ns": record_wall_ns(record),
            "session_id": record.get("session_id"),
            "turn_id": record.get("turn_id"),
            "kind": record.get("kind"),
            "name": record.get("name"),
            "input_ref": record.get("input_ref"),
            "output_ref": record.get("output_ref"),
        }
    )
    data = record.get("data")
    redacted = redact_value(dict(data), "data") if isinstance(data, Mapping) else {}
    shown["data"] = {
        key: REDACTED_TRANSCRIPT if key in WORD_KEYS else value for key, value in redacted.items()
    }
    error = record.get("error")
    shown["error"] = (
        redact_value({"type": error.get("type"), "message": error.get("message")})
        if isinstance(error, Mapping)
        else None
    )
    return shown


def stage_of(record: Mapping[str, Any]) -> str:
    """Return the pipeline stage that wrote ``record``, or an empty string."""
    data = record.get("data")
    stage = data.get("stage") if isinstance(data, Mapping) else None
    return str(stage) if stage else ""


def detail_of(record: Mapping[str, Any]) -> str:
    """Return the few fields that say which tool, part of an agent or error this is about."""
    parts: list[str] = []
    data = record.get("data")
    if isinstance(data, Mapping):
        for key in ("tool_name", "tool_call_id", "call_id", "phase", "unit_id", "unit_kind"):
            value = data.get(key)
            if value not in (None, ""):
                parts.append(f"{key}={redact_text(str(value))}")
    error = record.get("error")
    if isinstance(error, Mapping):
        if error.get("type"):
            parts.append(f"error_type={redact_text(str(error['type']))}")
        if error.get("omitted_error_fields"):
            parts.append(f"omitted_error_fields={error['omitted_error_fields']}")
    return "; ".join(parts)
