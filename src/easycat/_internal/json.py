"""Decoding JSON objects that arrive from peers, providers, and files."""

from __future__ import annotations

import json
from typing import Any


def decode_json_object(raw: object) -> dict[str, Any] | None:
    """Return the JSON object in *raw*, or ``None`` when it holds anything else.

    Accepts text only. Malformed input and nesting deep enough to exhaust the
    parser's recursion limit are both reported as ``None``, so an untrusted
    sender cannot raise through a receive loop.
    """
    if not isinstance(raw, str):
        return None
    try:
        decoded = json.loads(raw)
    except (RecursionError, ValueError):
        return None
    return decoded if isinstance(decoded, dict) else None
