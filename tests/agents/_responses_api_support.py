"""A Responses API to talk to, for the tests of its bridge."""

from __future__ import annotations

import json
from typing import Any, Self

import httpx

from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.agents.responses_api import RemoteResponsesAPIBridge
from easycat.cancel import CancelToken

from ._recorder_support import make_recorder
from .mock_responses_server import MockResponsesServer


def make_bridge(server: MockResponsesServer, **options: Any) -> RemoteResponsesAPIBridge:
    """Make a bridge that talks to ``server``."""
    options = {"model": "test-model", "api_key": "test-key", **options}
    bridge = RemoteResponsesAPIBridge(base_url="http://testserver", **options)
    bridge._client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server), base_url="http://testserver"
    )
    return bridge


async def make_sse_bridge(client: Any) -> RemoteResponsesAPIBridge:
    """Make a bridge that gets its responses from ``client``, or lines that make one."""
    bridge = RemoteResponsesAPIBridge(
        base_url="http://testserver", model="test-model", api_key="test-key"
    )
    await bridge._client.aclose()
    bridge._client = StaticSSEClient(client) if isinstance(client, list) else client
    return bridge


class StaticSSEClient:
    """Answers every request with the same lines, and then ends the stream."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    def stream(self, *_args: Any, **_kwargs: Any) -> Self:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        pass

    def raise_for_status(self) -> None:
        pass

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aclose(self) -> None:
        pass


async def run(
    bridge: RemoteResponsesAPIBridge,
    text: str,
    recorder: AgentRecorder | None = None,
    *,
    cancel_on: str | None = None,
    events: list[AgentBridgeEvent] | None = None,
) -> list[AgentBridgeEvent]:
    """Run one turn and return its events. They go to ``events`` too, for a turn that raises.

    ``cancel_on`` cancels the turn at the first event of that kind.
    """
    events = [] if events is None else events
    token = CancelToken()
    async for event in bridge.invoke(
        AgentTurnInput.from_text(text), recorder or make_recorder(), cancel_token=token
    ):
        events.append(event)
        if event.kind == cancel_on:
            token.cancel()
    return events


def sse(type_: str, **fields: Any) -> str:
    return "data: " + json.dumps({"type": type_, **fields})


def created(response_id: str) -> str:
    return sse("response.created", response={"id": response_id})


def completed(response_id: object) -> str:
    return sse("response.completed", response={"id": response_id})


def text(delta: str) -> str:
    return sse("response.output_text.delta", delta=delta)


def item_added(**item: Any) -> str:
    return sse("response.output_item.added", output_index=0, item=item)


def item_done(**item: Any) -> str:
    return sse("response.output_item.done", output_index=0, item=item)


CALL_ADDED = item_added(type="function_call", call_id="call_1", name="lookup")
CALL_DONE = item_done(type="function_call", call_id="call_1", name="lookup", arguments="{}")
CALL_OUTPUT = item_done(type="function_call_output", call_id="call_1", output="ok")
