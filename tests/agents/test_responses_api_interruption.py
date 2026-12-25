"""An interrupted turn is answered from the last response the caller heard in full."""

from __future__ import annotations

import asyncio

import pytest

from easycat.agents.base import AgentTurnInput
from easycat.cancel import CancelToken
from tests.agents._recorder_support import make_recorder

from ._responses_api_support import (
    CALL_ADDED,
    CALL_DONE,
    CALL_OUTPUT,
    StaticSSEClient,
    completed,
    created,
    make_bridge,
    make_sse_bridge,
    run,
    sse,
    text,
)
from .mock_responses_server import MockResponsesServer


async def test_completed_turn_interruption_rolls_chain_back_to_predecessor():
    server = MockResponsesServer()
    bridge = make_bridge(server)

    await run(bridge, "turn 1")
    first_id = bridge._last_completed_response_id

    server.response_text = "Second response that will be interrupted"
    await run(bridge, "turn 2")
    second_id = bridge._last_completed_response_id
    assert None not in (first_id, second_id)

    # The response is complete, but the caller heard only its start.
    bridge.apply_interruption("Second resp")

    assert bridge._last_completed_response_id == first_id
    assert bridge._completed_response_ids == [first_id]
    assert bridge._interrupted_response_id == second_id

    await run(bridge, "turn 3")

    third_request = server.received_requests[-1]
    assert third_request["previous_response_id"] == first_id
    assert {"role": "user", "content": "turn 2"} in third_request["input"]
    assert {"role": "assistant", "content": "Second resp..."} in third_request["input"]
    assert {"role": "user", "content": "turn 3"} in third_request["input"]


async def test_hard_close_clears_prior_turn_response_and_tool_snapshots():
    bridge = await make_sse_bridge(
        [
            created("resp_1"),
            CALL_ADDED,
            CALL_DONE,
            CALL_OUTPUT,
            completed("resp_1"),
        ]
    )
    await run(bridge, "turn 1")
    assert bridge._last_accumulated_items

    bridge._client = StaticSSEClient([created("resp_2"), text("partial")])
    stream = bridge.invoke(AgentTurnInput.from_text("turn 2"), make_recorder())

    assert (await stream.__anext__()).kind == "text_delta"
    assert bridge._last_turn_response_id == "resp_2"
    assert bridge._last_accumulated_items == []
    await stream.aclose()

    bridge.apply_interruption("partial")

    assert bridge._last_completed_response_id == "resp_1"
    assert bridge._completed_response_ids == ["resp_1"]
    assert bridge._replay_items == [
        {"role": "user", "content": "turn 2"},
        {"role": "assistant", "content": "partial..."},
    ]
    await bridge.aclose()


@pytest.mark.parametrize("third_response_completes", [False, True])
async def test_consecutive_interruptions_retain_consumed_replay_prefix(
    third_response_completes: bool,
) -> None:
    bridge = await make_sse_bridge([completed("resp_1")])
    await run(bridge, "turn 1")

    bridge._client = StaticSSEClient([created("resp_2"), text("answer 2"), completed("resp_2")])
    await run(bridge, "turn 2")
    bridge.apply_interruption("heard 2")
    body = bridge._build_request_body(AgentTurnInput.from_text("turn 3"))
    assert body["metadata"] == {
        "easycat.delivered_text": "heard 2",
        "easycat.cancellation_mode": "immediate_stop",
        "easycat.interrupted_response_id": "resp_2",
    }

    third_lines = [created("resp_3"), text("answer 3")]
    if third_response_completes:
        third_lines.append(completed("resp_3"))
    bridge._client = StaticSSEClient(third_lines)
    await run(bridge, "turn 3", cancel_on=None if third_response_completes else "text_delta")
    bridge.apply_interruption("heard 3")

    body = bridge._build_request_body(AgentTurnInput.from_text("turn 4"))

    assert {"role": "user", "content": "turn 2"} in body["input"]
    assert {"role": "assistant", "content": "heard 2..."} in body["input"]
    assert {"role": "user", "content": "turn 3"} in body["input"]
    assert {"role": "assistant", "content": "heard 3..."} in body["input"]
    assert body["input"][-1] == {"role": "user", "content": "turn 4"}
    await bridge.aclose()


async def test_the_next_request_has_the_heard_text_and_a_note():
    server = MockResponsesServer()
    server.response_text = "Full response text"
    bridge = make_bridge(server)
    await run(bridge, "hello")

    bridge.apply_interruption("Full resp")
    await run(bridge, "continue")

    items = server.received_requests[-1]["input"]
    assert [item["content"] for item in items if item["role"] == "assistant"] == ["Full resp..."]
    assert {item["role"] for item in items} == {"user", "assistant", "developer"}


async def test_interruption_drops_pending_post_processed_assistant_history():
    server = MockResponsesServer()
    server.response_text = "**Full response text**"
    bridge = make_bridge(server)

    await run(bridge, "hello")

    bridge.replace_last_assistant_text("Full response text")
    bridge.apply_interruption("Full resp")

    body = bridge._build_request_body(AgentTurnInput.from_text("continue"))
    assistant_items = [item for item in body["input"] if item.get("role") == "assistant"]
    assert [item["content"] for item in assistant_items] == ["Full resp..."]


async def test_interruption_with_tool_calls_preserved():
    server = MockResponsesServer()
    server.tool_calls = [("search", '{"q":"test"}', '{"results":["a"]}')]
    server.response_text = "Found results"
    bridge = make_bridge(server)

    await run(bridge, "search")

    bridge.apply_interruption("Found")

    assert bridge._replay_items is not None
    types = [item.get("type", "") for item in bridge._replay_items]
    assert "function_call" in types
    assert "function_call_output" in types


@pytest.mark.parametrize("malformed_item", [["function_call"], "function_call"])
async def test_an_item_that_is_no_object_is_not_replayed(malformed_item: object) -> None:
    bridge = await make_sse_bridge(
        [
            sse("response.output_item.done", item=malformed_item),
            text("Hello"),
            completed("resp_1"),
        ]
    )
    await run(bridge, "hello")

    bridge.apply_interruption("partial")

    assert bridge._last_accumulated_items == []
    assert all(isinstance(item, dict) for item in bridge._replay_items)


@pytest.mark.parametrize(
    ("delivered_text", "expected_reply"), [("hello world", "hello world..."), ("", None)]
)
def test_replayed_turn_carries_only_the_heard_text(delivered_text, expected_reply):
    bridge = make_bridge(MockResponsesServer())
    bridge._last_user_text = "question"

    bridge.apply_interruption(delivered_text)

    replies = [i["content"] for i in bridge._replay_items if i.get("role") == "assistant"]
    assert replies == ([expected_reply] if expected_reply is not None else [])


async def test_cancel_stops_stream():
    server = MockResponsesServer()
    server.response_text = "A long response with many words"
    bridge = make_bridge(server)

    events = await run(bridge, "hi", cancel_on="text_delta")

    assert [event.kind for event in events] == ["text_delta", "done"]


async def test_a_cancel_ends_a_turn_that_waits_for_the_next_line():
    class _Idle(StaticSSEClient):
        def __init__(self) -> None:
            self.waiting = asyncio.Event()
            self.closed: list[str] = []

        async def aiter_lines(self):
            try:
                yield text("partial")
                self.waiting.set()
                await asyncio.Event().wait()
            finally:
                self.closed.append("lines")

        async def __aexit__(self, *_exc_info: object) -> None:
            self.closed.append("response")

        async def aclose(self) -> None:
            self.closed.append("client")

    client = _Idle()
    bridge = await make_sse_bridge(client)
    token = CancelToken()
    stream = bridge.invoke(AgentTurnInput.from_text("hello"), make_recorder(), cancel_token=token)
    assert (await anext(stream)).kind == "text_delta"
    pending = asyncio.create_task(anext(stream))
    await client.waiting.wait()

    token.cancel()

    assert (await asyncio.wait_for(pending, timeout=5.0)).kind == "done"
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert client.closed == ["lines", "response"]
    await bridge.aclose()
    assert client.closed == ["lines", "response", "client"]


async def test_cancel_during_tool_call_drains_through_tool_result():
    server = MockResponsesServer()
    server.tool_calls = [("lookup", '{"id":"1"}', '{"ok":true}')]
    server.response_text = "finished"
    bridge = make_bridge(server)
    events = await run(bridge, "run tool", cancel_on="tool_started")

    assert "tool_result" in [event.kind for event in events]
    assert events[-1].kind == "done"


async def test_cancelled_tool_drain_suppresses_post_cancel_model_text():
    """The turn goes on to the result of its tool, but nothing more is spoken."""
    bridge = await make_sse_bridge(
        [
            created("resp_drain"),
            text("before"),
            CALL_ADDED,
            # The caller cancels here.
            text("LEAKED"),
            CALL_DONE,
            CALL_OUTPUT,
            completed("resp_drain"),
        ]
    )
    events = await run(bridge, "run tool", cancel_on="tool_started")

    assert [event.kind for event in events] == [
        "text_delta",
        "tool_started",
        "tool_result",
        "done",
    ]
    assert events[0].text == events[-1].text == "before"
    await bridge.aclose()
