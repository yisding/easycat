"""JSON-safe serialization for journal records and config snapshots.

The bundle export and the live debugger both use it, so a record looks the same in both.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

from easycat.journal.sanitize import safe_config_snapshot


def json_safe_value(value: Any) -> Any:
    """Turn *value* and everything in it into what JSON can hold.

    Dataclasses and other objects become dicts of their public fields. Sets are sorted, so
    that the same record always gives the same text.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if hasattr(value, "value") and not isinstance(value, (str, bytes, int, float, bool)):
        return json_safe_value(value.value)
    if dataclasses.is_dataclass(value):
        return {
            field.name: json_safe_value(getattr(value, field.name))
            for field in dataclasses.fields(value)
            if not field.name.startswith("_")
        }
    if isinstance(value, Mapping):
        return {str(k): json_safe_value(v) for k, v in value.items()}
    if isinstance(value, set | frozenset):
        return sorted((json_safe_value(v) for v in value), key=repr)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [json_safe_value(v) for v in value]
    if hasattr(value, "__dict__"):
        return {k: json_safe_value(v) for k, v in value.__dict__.items() if not k.startswith("_")}
    return value


def record_to_dict(record: Any) -> dict[str, Any]:
    """Turn a journal record into a dict with all its fields, also those of a subclass."""
    value = json_safe_value(record)
    return value if isinstance(value, dict) else record


def safe_config_snapshot_from_session(session: Any) -> dict[str, Any]:
    """Return the allowlisted, secret-redacted config snapshot for *session*.

    A session that EasyCat built keeps the settings it was built from in
    ``_easycat_config``. One made of ready parts has only ``_config``, whose
    providers show as ``<object>``.
    """
    config = getattr(session, "_easycat_config", None) or getattr(session, "_config", None)
    if config is None:
        return {}
    return safe_config_snapshot(config)


__all__ = [
    "json_safe_value",
    "record_to_dict",
    "safe_config_snapshot_from_session",
]
