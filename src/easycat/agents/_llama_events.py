"""Read the events and results of LlamaIndex workflows, in this process or from a server.

A workflow server sends each event in an envelope. An event class that exists only on
the server cannot be loaded here, so the envelope itself is read then.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_TEXT_FIELDS = (
    "delta",
    "text_delta",
    "chunk",
    "msg",
    "prefix",
    "prompt",
    "question",
    "text",
    "content",
    "message",
    "response",
    "output",
    "result",
)


def load_remote_event(envelope: Any) -> Any:
    """Return the event in an envelope, or what was passed if there is none to load."""
    load_event = getattr(envelope, "load_event", None)
    if not callable(load_event):
        return envelope
    try:
        event = load_event()
    except Exception:
        logger.debug("Failed to load LlamaAgents remote event", exc_info=True)
        return envelope
    return envelope if event is None else event


_TERMINAL_EVENT_NAMES = frozenset(
    {
        "StopEvent",
        "WorkflowTimedOutEvent",
        "WorkflowCancelledEvent",
        "WorkflowFailedEvent",
        "IdleReleasedEvent",
    }
)


def _event_names(event: Any) -> set[str]:
    """Name the event's class and its base classes.

    The envelope of a remote event names the class in ``type``. When only the server
    knows that class, ``types`` lists the base classes that a client can recognise.
    """
    names = [base.__name__ for base in type(event).__mro__]
    event_type = getattr(event, "type", None)
    if isinstance(event_type, str):
        names.append(event_type)
    types = getattr(event, "types", None)
    if isinstance(types, list):
        names += map(str, types)
    return {name.rsplit(".", 1)[-1] for name in names}


def is_stop_event(event: Any) -> bool:
    return bool(_event_names(event) & _TERMINAL_EVENT_NAMES)


def is_input_required_event(event: Any) -> bool:
    return "InputRequiredEvent" in _event_names(event)


def event_text(value: Any) -> str | None:
    data = _event_mapping(value)
    for key in _TEXT_FIELDS:
        if key in data:
            text = data[key]
            if isinstance(text, str):
                return text
            if isinstance(text, dict):
                nested_text = event_text(text)
                if nested_text is not None:
                    return nested_text
            elif text is not None and not isinstance(text, (list, tuple, set)):
                return str(text)

    nested = data.get("value")
    if isinstance(nested, dict):
        return event_text(nested)
    return None


def _event_mapping(event: Any) -> dict[str, Any]:
    data: dict[str, Any]
    if isinstance(event, dict):
        data = dict(event)
        extra = data.get("_data")
        if isinstance(extra, dict):
            data.update(extra)
        return data
    model_dump = getattr(event, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump()
            if isinstance(dumped, dict):
                data = dict(dumped)
                extra = data.get("_data")
                if isinstance(extra, dict):
                    data.update(extra)
                return data
        except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
            pass

    data = {}
    for key in (*_TEXT_FIELDS, "value", "result"):
        try:
            if hasattr(event, key):
                data[key] = getattr(event, key)
        except Exception:  # noqa: BLE001, S112 invalid remote item is skipped
            continue
    return data


def remote_result(value: Any) -> Any:
    """Return what a remote workflow returned, as awaiting a local one would.

    The server stores the last event, which is normally a ``StopEvent`` with the value.
    """
    if value is None:
        return None
    unwrapped = load_remote_event(value)
    if not is_stop_event(unwrapped):
        return unwrapped
    if hasattr(unwrapped, "result"):
        return unwrapped.result
    # A ``StopEvent`` class of the server. Its fields are in the envelope's ``value``.
    serialized = getattr(unwrapped, "value", None)
    if isinstance(serialized, dict):
        if "result" in serialized:
            return serialized["result"]
        nested = serialized.get("value")
        if isinstance(nested, dict) and "result" in nested:
            return nested["result"]
    return unwrapped


def output_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    result = load_remote_event(result)
    if isinstance(result, str):
        return result
    text = event_text(result)
    if text is not None:
        return text
    if isinstance(result, dict):
        for key in ("result", "value"):
            if key in result:
                return output_text(result[key])
    if result is None:
        return ""
    # The workflow ended without a word. Do not speak the ``repr`` of its event.
    if is_stop_event(result):
        return ""
    return str(result)
