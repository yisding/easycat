"""Read the fields of a record that is a plain dict.

Anybody can write a bundle, so a field can have another type than the one EasyCat writes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def record_sequence(record: Mapping[str, Any]) -> int | None:
    sequence = record.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int):
        return None
    return sequence


def record_name(record: Mapping[str, Any]) -> str:
    name = record.get("name")
    return name if isinstance(name, str) else ""


def record_data(record: Mapping[str, Any]) -> dict[str, Any]:
    data = record.get("data")
    return data if isinstance(data, dict) else {}


def record_stage(record: Mapping[str, Any]) -> str:
    """Return the stage that wrote the record, or ``""`` if no stage did."""
    stage = record_data(record).get("stage")
    return stage if isinstance(stage, str) else ""
