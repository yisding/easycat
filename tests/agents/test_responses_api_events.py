"""One line of a Responses API stream becomes one event of the bridge."""

from __future__ import annotations

from typing import Any

import pytest

from easycat.agents._responses_api_events import parse_sse_line, translate_sse_event
from easycat.journal import InMemoryRingBuffer
from tests.agents._recorder_support import make_recorder

from ._responses_api_support import (
    text,
)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "  ",
        ": keep-alive",
        "event: message",
        "data: not json",
        'data: {"type":' + "9" * 5000 + "}",
        "data: []",
        'data: {"delta": "hi"}',
        'data: {"type": []}',
        'data: {"type": {}}',
        'data: {"type": 1}',
        'data: {"type": true}',
    ],
)
def test_a_line_that_is_not_an_event_is_skipped(line: str) -> None:
    assert parse_sse_line(line) is None


def test_a_line_is_the_type_of_an_event_and_its_data() -> None:
    event_type, data = parse_sse_line(text("hi"))
    assert event_type == "response.output_text.delta"
    assert data["delta"] == "hi"


@pytest.mark.parametrize(
    ("event_type", "data"),
    [
        ("response.completed", {}),
        ("response.failed", {}),
        ("response.some_unknown_event", {}),
        ("response.output_item.done", {"item": None}),
        ("response.output_item.done", {"item": []}),
        ("response.output_item.done", {"item": "function_call_output"}),
    ],
)
def test_an_event_that_says_nothing_to_the_caller_is_skipped(event_type: str, data: Any) -> None:
    assert translate_sse_event(event_type, data, make_recorder()) is None


def test_text_delta():
    rec = make_recorder()
    ev = translate_sse_event(
        "response.output_text.delta",
        {"delta": "hello"},
        rec,
    )
    assert ev is not None
    assert ev.kind == "text_delta"
    assert ev.text == "hello"


def test_tool_delta():
    rec = make_recorder()
    ev = translate_sse_event(
        "response.function_call_arguments.delta",
        {"delta": '{"x":', "call_id": "c1"},
        rec,
    )
    assert ev is not None
    assert ev.kind == "tool_delta"
    assert ev.call_id == "c1"


def test_tool_delta_ignores_non_scalar_call_id_for_pending_lookup():
    journal = InMemoryRingBuffer(capacity=1000)
    rec = make_recorder(journal)
    pending = {"safe": "get_weather"}

    ev = translate_sse_event(
        "response.function_call_arguments.delta",
        {"delta": '{"x":', "call_id": ["malformed"]},
        rec,
        pending,
    )

    assert ev is not None
    assert ev.kind == "tool_delta"
    assert ev.call_id == ""
    assert pending == {"safe": "get_weather"}
    tool_records = [r for r in journal.read() if r.name == "tool_phase_changed"]
    assert tool_records[-1].data["call_id"] == ""


def test_tool_delta_item_id_resolves_through_alias_map():
    """A spec-shaped delta (``item_id`` only) maps to the item's ``call_id``."""
    journal = InMemoryRingBuffer(capacity=1000)
    rec = make_recorder(journal)
    pending: dict[str, str] = {}
    aliases: dict[str, str] = {}

    started = translate_sse_event(
        "response.output_item.added",
        {
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "get_weather",
            }
        },
        rec,
        pending,
        aliases,
    )
    delta = translate_sse_event(
        "response.function_call_arguments.delta",
        {"item_id": "fc_1", "output_index": 0, "delta": '{"x":'},
        rec,
        pending,
        aliases,
    )

    assert started is not None and started.call_id == "call_1"
    assert aliases == {"fc_1": "call_1"}
    assert delta is not None
    assert delta.kind == "tool_delta"
    assert delta.call_id == "call_1"
    tool_records = [r for r in journal.read() if r.name == "tool_phase_changed"]
    assert tool_records[-1].data["call_id"] == "call_1"
    assert tool_records[-1].data["tool_name"] == "get_weather"

    result = translate_sse_event(
        "response.output_item.done",
        {"item": {"type": "function_call_output", "call_id": "call_1", "output": "ok"}},
        rec,
        pending,
        aliases,
    )

    assert result is not None and result.call_id == "call_1"
    assert aliases == {}
    assert pending == {}


def test_tool_delta_explicit_call_id_wins_over_item_alias():
    rec = make_recorder()

    ev = translate_sse_event(
        "response.function_call_arguments.delta",
        {"call_id": "call_explicit", "item_id": "fc_1", "delta": "{}"},
        rec,
        {"call_explicit": "lookup"},
        {"fc_1": "call_1"},
    )

    assert ev is not None
    assert ev.call_id == "call_explicit"


@pytest.mark.parametrize("call_id", [None, "", ["malformed"]])
def test_tool_delta_unknown_item_id_passes_through(call_id: object):
    rec = make_recorder()

    ev = translate_sse_event(
        "response.function_call_arguments.delta",
        {"call_id": call_id, "item_id": "fc_unknown", "delta": "{}"},
        rec,
        {},
        {"fc_1": "call_1"},
    )

    assert ev is not None
    assert ev.call_id == "fc_unknown"


def test_tool_delta_item_id_without_alias_map_is_unchanged():
    rec = make_recorder()

    ev = translate_sse_event(
        "response.function_call_arguments.delta",
        {"item_id": "fc_1", "delta": "{}"},
        rec,
    )

    assert ev is not None
    assert ev.call_id == "fc_1"


def test_function_call_added_without_item_id_records_no_alias():
    rec = make_recorder()
    aliases: dict[str, str] = {}

    translate_sse_event(
        "response.output_item.added",
        {"item": {"type": "function_call", "call_id": "call_1", "name": "lookup"}},
        rec,
        {},
        aliases,
    )

    assert aliases == {}


def test_function_call_added():
    journal = InMemoryRingBuffer(capacity=1000)
    rec = make_recorder(journal)
    ev = translate_sse_event(
        "response.output_item.added",
        {
            "item": {
                "type": "function_call",
                "name": "get_weather",
                "call_id": "c1",
            }
        },
        rec,
    )
    assert ev is not None
    assert ev.kind == "tool_started"
    assert ev.tool_name == "get_weather"

    records = journal.read()
    tool_records = [r for r in records if r.name == "tool_phase_changed"]
    assert len(tool_records) == 1
    assert tool_records[0].data["phase"] == "start"


def test_function_call_added_ignores_non_scalar_pending_key():
    rec = make_recorder()
    pending = {}

    ev = translate_sse_event(
        "response.output_item.added",
        {
            "item": {
                "type": "function_call",
                "name": "get_weather",
                "call_id": {"malformed": "object"},
            }
        },
        rec,
        pending,
    )

    assert ev is not None
    assert ev.kind == "tool_started"
    assert ev.call_id == ""
    assert pending == {}


@pytest.mark.parametrize("item", [None, [], "function_call"])
def test_function_call_added_ignores_malformed_item(item: object):
    rec = make_recorder()

    ev = translate_sse_event("response.output_item.added", {"item": item}, rec)

    assert ev is None


def test_function_call_done_returns_none():
    rec = make_recorder()
    ev = translate_sse_event(
        "response.output_item.done",
        {"item": {"type": "function_call", "name": "get_weather", "call_id": "c1"}},
        rec,
    )
    assert ev is None


def test_function_call_output_done():
    journal = InMemoryRingBuffer(capacity=1000)
    rec = make_recorder(journal)
    ev = translate_sse_event(
        "response.output_item.done",
        {
            "item": {
                "type": "function_call_output",
                "call_id": "c1",
                "output": "result",
            }
        },
        rec,
    )
    assert ev is not None
    assert ev.kind == "tool_result"
    assert ev.result == "result"


def test_function_call_output_ignores_non_scalar_pending_key():
    rec = make_recorder()
    pending = {"safe": "get_weather"}

    ev = translate_sse_event(
        "response.output_item.done",
        {
            "item": {
                "type": "function_call_output",
                "call_id": ["malformed"],
                "output": "result",
            }
        },
        rec,
        pending,
    )

    assert ev is not None
    assert ev.kind == "tool_result"
    assert ev.call_id == ""
    assert ev.result == "result"
    assert pending == {"safe": "get_weather"}
