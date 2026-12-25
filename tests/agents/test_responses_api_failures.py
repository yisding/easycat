"""A stream that breaks the protocol fails the turn, and commits nothing."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from easycat.journal import InMemoryRingBuffer
from tests.agents._recorder_support import make_recorder

from ._responses_api_support import (
    CALL_ADDED,
    CALL_DONE,
    completed,
    created,
    item_added,
    item_done,
    make_bridge,
    make_sse_bridge,
    run,
    sse,
    text,
)
from .mock_responses_server import MockResponsesServer


def _call_arguments(item_id: object) -> str:
    return sse(
        "response.function_call_arguments.delta", item_id=item_id, output_index=0, delta="{}"
    )


_CALL_WITH_ITEM_ID = item_added(type="function_call", id="fc_1", call_id="call_1", name="lookup")


@pytest.mark.parametrize(
    ("lines", "message", "kinds"),
    [
        *(
            ([text("partial"), completed(bad_id)], "nonblank string response id", ["text_delta"])
            for bad_id in (None, "", "  ", 123, ["bad"])
        ),
        ([], "before response.completed", []),
        ([text("partial")], "before response.completed", ["text_delta"]),
        *(
            ([sse("response.failed", response=bad)], "Responses API failed: unknown error", [])
            for bad in ([], {"error": []}, {"error": {"message": []}})
        ),
        ([item_done(type="function_call_output", call_id="orphan")], "orphan tool_result", []),
        ([item_added(type="function_call", call_id="")], "without a nonblank call_id", []),
        ([CALL_ADDED, CALL_ADDED], "duplicate tool_started", ["tool_started"]),
        (
            [CALL_ADDED, item_done(type="function_call_output", call_id="")],
            "without a nonblank call_id",
            ["tool_started"],
        ),
        (
            [_CALL_WITH_ITEM_ID, _call_arguments("fc_unknown")],
            "orphan tool_delta for call_id 'fc_unknown'",
            ["tool_started"],
        ),
        (
            [_CALL_WITH_ITEM_ID, _call_arguments(["fc_1"])],
            "without a nonblank call_id",
            ["tool_started"],
        ),
        (
            [CALL_ADDED, completed("resp_1")],
            "completed arrived with pending tool calls",
            ["tool_started"],
        ),
    ],
)
async def test_a_broken_stream_fails_the_turn(
    lines: list[str], message: str, kinds: list[str]
) -> None:
    await _check_failure([created("resp_1"), *lines], message, kinds)


@pytest.mark.parametrize(
    ("last_line", "message"),
    [
        (CALL_DONE, "ended with pending tool calls"),
        (
            sse("response.failed", response={"error": {"message": "tool crashed"}}),
            "Responses API failed: tool crashed",
        ),
    ],
)
async def test_a_cancelled_turn_still_fails_if_its_tool_never_ends(
    last_line: str, message: str
) -> None:
    lines = [created("resp_1"), CALL_ADDED, last_line]
    await _check_failure(lines, message, ["tool_started"], cancel_on="tool_started")


async def _check_failure(
    lines: list[str], message: str, kinds: list[str], cancel_on: str | None = None
) -> None:
    bridge = await make_sse_bridge(lines)
    journal = InMemoryRingBuffer(capacity=1000)
    events: list[Any] = []

    with pytest.raises(RuntimeError, match=message):
        await run(bridge, "hi", make_recorder(journal), cancel_on=cancel_on, events=events)

    assert [event.kind for event in events] == kinds
    assert bridge._last_completed_response_id is None
    assert bridge._completed_response_ids == []
    assert bridge._response_count == 0
    assert "framework_error" in [record.name for record in journal.read()]


@pytest.mark.parametrize(
    ("setting", "value", "error", "message"),
    [
        ("fail_on_next", "Internal server error", RuntimeError, "Responses API failed"),
        ("status_code_override", 500, httpx.HTTPStatusError, "500"),
    ],
)
async def test_a_failing_server_fails_the_turn(
    setting: str, value: object, error: type[Exception], message: str
) -> None:
    server = MockResponsesServer()
    setattr(server, setting, value)
    journal = InMemoryRingBuffer(capacity=1000)

    with pytest.raises(error, match=message):
        await run(make_bridge(server), "hi", make_recorder(journal))

    assert "framework_error" in [record.name for record in journal.read()]
