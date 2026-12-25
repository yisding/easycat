"""Tell a real credential from one that nobody has filled in yet."""

from __future__ import annotations

import re
from typing import TypeGuard

# What our `.env.example` files and our documentation have in the place of a real value.
_EXAMPLE = re.compile(
    r"(sk-)?your[-_].*|\w+://your-public-host.*|(sk-)?\.\.\.|<.*>|change[-_]?me", re.IGNORECASE
)


def is_example_value(value: str) -> bool:
    """Return whether ``value`` was copied from an example."""
    return _EXAMPLE.fullmatch(value.strip()) is not None


def has_usable_credential(value: object) -> TypeGuard[str]:
    """Return whether ``value`` can be a credential: a string that is not blank or an example."""
    return isinstance(value, str) and bool(value.strip()) and not is_example_value(value)
