"""Check a setting that takes one of a few words."""

from __future__ import annotations

from collections.abc import Collection
from typing import Literal, TypeAlias

# What an audio stage does when the package behind it is not installed: go on without the
# stage and warn, or refuse to start.
FallbackPolicy: TypeAlias = Literal["passthrough", "error"]


def require_choice(name: str, value: object, choices: Collection[object]) -> None:
    """Raise :class:`ValueError` unless *value* is one of *choices*."""
    if value not in choices:
        allowed = ", ".join(repr(choice) for choice in choices)
        raise ValueError(f"{name} must be one of {allowed}, not {value!r}")
