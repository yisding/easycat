"""A tool ends the call through the ``SessionActions`` of its own conversation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat import SessionActions, VoiceApp
from easycat.agents import OpenAIAgentsBridge, PydanticAIBridge
from easycat.events import SessionActionCompleted
from easycat.testing import scripted_session


def _openai_agent(called_with: list[Any]) -> Any:
    """A real Agents SDK agent whose model always calls ``hang_up``, and then says bye."""
    agents = pytest.importorskip("agents")
    from openai.types.responses import (
        Response,
        ResponseCompletedEvent,
        ResponseFunctionToolCall,
        ResponseOutputMessage,
        ResponseOutputText,
    )

    def hang_up(ctx: Any) -> str:
        """End the call."""
        called_with.append(ctx.context)
        ctx.context.end_call(reason="bye")
        return "done"

    hang_up.__annotations__["ctx"] = agents.RunContextWrapper[Any]

    class Model(agents.Model):  # type: ignore[name-defined, misc]
        async def get_response(self, *_args: Any, **_kwargs: Any) -> Any:
            raise NotImplementedError

        async def stream_response(self, _instructions: Any, items: Any, *_args: Any, **_: Any):
            has_called = any(
                isinstance(item, dict) and item.get("type") == "function_call_output"
                for item in items
            )
            output: Any = ResponseFunctionToolCall(
                arguments="{}", call_id="call-1", name="hang_up", type="function_call"
            )
            if has_called:
                text = ResponseOutputText(text="Bye!", type="output_text", annotations=[])
                output = ResponseOutputMessage(
                    id="msg-1",
                    content=[text],
                    role="assistant",
                    status="completed",
                    type="message",
                )
            yield ResponseCompletedEvent(
                type="response.completed",
                sequence_number=0,
                response=Response(
                    id="resp-1",
                    created_at=0,
                    model="offline",
                    object="response",
                    output=[output],
                    tool_choice="none",
                    tools=[],
                    parallel_tool_calls=False,
                ),
            )

    return agents.Agent(name="phone", model=Model(), tools=[agents.function_tool(hang_up)])


def _pydantic_agent(called_with: list[Any]) -> Any:
    """A real PydanticAI agent whose model does the same."""
    pydantic_ai = pytest.importorskip("pydantic_ai")
    from pydantic_ai.models.function import DeltaToolCall, FunctionModel

    async def reply(messages: list[Any], _info: Any) -> AsyncIterator[Any]:
        if any(part.part_kind == "tool-return" for part in messages[-1].parts):
            yield "Bye!"
        else:
            yield {0: DeltaToolCall(name="hang_up", json_args="{}", tool_call_id="call-1")}

    agent = pydantic_ai.Agent(FunctionModel(stream_function=reply), deps_type=SessionActions)

    def hang_up(ctx: Any) -> str:
        """End the call."""
        called_with.append(ctx.deps)
        ctx.deps.end_call(reason="bye")
        return "done"

    hang_up.__annotations__["ctx"] = pydantic_ai.RunContext[SessionActions]
    agent.tool(hang_up)
    return agent


AGENTS = pytest.mark.parametrize("make_agent", [_openai_agent, _pydantic_agent])


@AGENTS
async def test_a_tool_ends_its_own_call(make_agent: Any) -> None:
    called_with: list[Any] = []
    app = VoiceApp(make_agent(called_with), session_actions=SessionActions)

    for _ in range(2):
        ended = asyncio.Event()
        session = scripted_session(app)
        session.on(SessionActionCompleted, lambda _event, ended=ended: ended.set())
        async with session:
            await asyncio.wait_for(ended.wait(), timeout=5)

    first, second = called_with
    assert isinstance(first, SessionActions)
    assert first is not second


@AGENTS
async def test_a_context_of_your_own_comes_first(make_agent: Any) -> None:
    mine, called_with = SessionActions(), []
    agent = make_agent(called_with)
    bridge = (
        OpenAIAgentsBridge(agent, context=mine)
        if make_agent is _openai_agent
        else PydanticAIBridge(agent=agent, deps=mine)
    )

    async with VoiceApp(bridge, session_actions=SessionActions).session("text") as session:
        await session.send_text("bye")

    assert called_with == [mine]
