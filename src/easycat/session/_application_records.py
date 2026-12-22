"""Validation for records an application appends through :meth:`Session.record`."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any, cast

from easycat.runtime.record_contracts import BUILTIN_JOURNAL_RECORD_CONTRACTS


def validate_application_record_name(name: str) -> None:
    if not isinstance(name, str):
        raise ValueError("Application journal record name must be a string")  # noqa: TRY004 domain-specific validation error
    if name in BUILTIN_JOURNAL_RECORD_CONTRACTS:
        raise ValueError(f"Journal record name {name!r} is reserved by EasyCat")
    if not name.startswith("app.") or not name.removeprefix("app.").strip():
        raise ValueError("Application journal record names must use the 'app.<name>' namespace")


def application_record_tags(tags: object) -> frozenset[str]:
    if isinstance(tags, (str, bytes)) or tags is None:
        raise ValueError("Application journal record tags must be an iterable of strings")
    try:
        frozen = frozenset(cast(Iterable[object], tags))
    except TypeError as exc:
        raise ValueError("Application journal record tags must be an iterable of strings") from exc
    for tag in frozen:
        if not isinstance(tag, str) or not tag:
            raise ValueError("Application journal record tags must be non-empty strings")
        if "," in tag:
            raise ValueError("Application journal record tags must not contain commas")
    return cast(frozenset[str], frozen)


def application_record_data(data: object) -> dict[str, Any]:
    """Return a deep copy of *data*, rejecting anything JSON cannot represent."""
    if not isinstance(data, dict):
        raise ValueError("Application journal record data must be a dictionary")  # noqa: TRY004 domain-specific validation error
    return _snapshot_container(data, "data", set())


def _snapshot(value: Any, path: str, active: set[int]) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Application journal record {path} must be finite")
        return value
    if isinstance(value, (dict, list)):
        return _snapshot_container(value, path, active)
    raise ValueError(f"Application journal record {path} must contain only JSON-native values")


def _snapshot_container(value: dict[Any, Any] | list[Any], path: str, active: set[int]) -> Any:
    """Copy one container; *active* holds the ids on the current path, to catch cycles."""
    identity = id(value)
    if identity in active:
        raise ValueError(f"Application journal record {path} contains a cycle")
    active.add(identity)
    try:
        if isinstance(value, list):
            return [_snapshot(item, f"{path}[{i}]", active) for i, item in enumerate(value)]
        snapshot: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(  # noqa: TRY004 domain-specific validation error
                    f"Application journal record {path} keys must be strings"
                )
            snapshot[key] = _snapshot(item, f"{path}.{key}", active)
        return snapshot
    finally:
        active.remove(identity)
