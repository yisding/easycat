"""Events as ``astream_events()`` of LangChain and LangGraph yields them."""

from __future__ import annotations

from typing import Any


def stream_event(
    kind: str,
    name: str,
    run_id: str,
    *parent_ids: str,
    metadata: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    **data: Any,
) -> dict[str, Any]:
    """Make the event ``on_<kind>`` of the run ``run_id``, with ``data``."""
    event = {
        "event": f"on_{kind}",
        "name": name,
        "run_id": run_id,
        "parent_ids": list(parent_ids),
        "data": data,
    }
    if metadata is not None:
        event["metadata"] = metadata
    if tags is not None:
        event["tags"] = tags
    return event
