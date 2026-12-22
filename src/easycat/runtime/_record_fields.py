"""Type-checked reads of fields on serialized journal records.

Bundles and live journals hand records around as plain dicts, and a bundle can
come from an untrusted source, so callers must not assume a field's type.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def record_sequence(record: Mapping[str, Any]) -> int | None:
    """Return the record's sequence number, or ``None`` when it is not an int."""
    sequence = record.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int):
        return None
    return sequence


def record_name(record: Mapping[str, Any]) -> str:
    """Return the record's name, or ``""`` when it is not a string."""
    name = record.get("name")
    return name if isinstance(name, str) else ""
