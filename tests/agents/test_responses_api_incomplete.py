"""A reply that the server cuts short must not be taken for a lost stream, nor forgotten.

A Responses API ends a reply that reaches the token limit with ``response.incomplete`` instead of
``response.completed``. ``RemoteResponsesAPIBridge`` does not know that event. The turn fails with
"stream ended before response.completed", and the next request leaves it out: the caller's
message, the tool calls that the server made, and the sentences that the bot has spoken.

The second test sets a policy: an error that names the reason is not enough, because the caller
has heard part of the reply and the server has run the tool.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any, Self

import pytest

from easycat.agents.base import AgentBridgeEvent

from ._responses_api_support import (
    CALL_ADDED,
    CALL_DONE,
    StaticSSEClient,
    completed,
    created,
    item_done,
    make_sse_bridge,
    run,
    sse,
    text,
)

_TOOL_OUTPUT = "Booked, reference 42"
_SPOKEN = "Your table is booked."
_REPLY = f"{_SPOKEN} The reference is"
_REASON = "max_output_tokens"
_INCOMPLETE = sse(
    "response.incomplete",
    response={
        "id": "resp_1",
        "status": "incomplete",
        "incomplete_details": {"reason": _REASON},
    },
)

_ENDINGS = [
    pytest.param(completed("resp_1"), id="completed"),
    pytest.param(
        _INCOMPLETE,
        id="incomplete",
        marks=pytest.mark.xfail(
            strict=True,
            raises=AssertionError,
            reason="RemoteResponsesAPIBridge does not handle response.incomplete",
        ),
    ),
]


class _RecordingClient(StaticSSEClient):
    """Answers each request with the next of ``replies``, and keeps the request bodies."""

    def __init__(self, *replies: list[str]) -> None:
        super().__init__([])
        self._replies = list(replies)
        self.bodies: list[dict[str, Any]] = []

    def stream(self, *_args: Any, **kwargs: Any) -> Self:
        self.bodies.append(kwargs["json"])
        self._lines = self._replies.pop(0)
        return self


def _first_reply(ending: str) -> list[str]:
    output = item_done(type="function_call_output", call_id="call_1", output=_TOOL_OUTPUT)
    return [created("resp_1"), CALL_ADDED, CALL_DONE, output, text(_REPLY), ending]


@pytest.mark.parametrize("ending", _ENDINGS)
async def test_a_reply_cut_short_is_not_reported_as_a_lost_stream(ending: str) -> None:
    bridge = await make_sse_bridge(_first_reply(ending))
    events: list[AgentBridgeEvent] = []
    error = ""

    try:
        await run(bridge, "Book a table", events=events)
    except RuntimeError as exc:
        error = str(exc)

    # Whether such a turn succeeds is open here. If it fails, the error has to say why.
    finished = bool(events) and events[-1].kind == "done" and events[-1].text == _REPLY
    assert finished or _REASON in error, error


@pytest.mark.parametrize("ending", _ENDINGS)
async def test_the_next_request_knows_a_reply_that_was_cut_short(ending: str) -> None:
    client = _RecordingClient(
        _first_reply(ending), [created("resp_2"), text("It is 42."), completed("resp_2")]
    )
    bridge = await make_sse_bridge(client)

    # The first test is about this error.
    with contextlib.suppress(RuntimeError):
        await run(bridge, "Book a table")
    await run(bridge, "What is my reference?")

    # Either the server continues from that response, or the request brings its contents along.
    request = client.bodies[1]
    sent_again = json.dumps(request["input"])
    assert request.get("previous_response_id") == "resp_1" or all(
        part in sent_again for part in ("Book a table", _TOOL_OUTPUT, _SPOKEN)
    ), request
