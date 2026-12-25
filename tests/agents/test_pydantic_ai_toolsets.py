"""The tools of a PydanticAI agent: its own toolsets, or the MCP servers of the bot."""

from __future__ import annotations

from typing import Any

import pytest

from easycat.agents import pydantic_ai
from easycat.agents.base import AgentTurnInput, BridgeInputError
from easycat.agents.pydantic_ai import PydanticAIBridge
from easycat.agents.runner import inject_agent_runtime
from tests.agents._pydantic_ai_support import FakeAgent, graph_bridge
from tests.agents._recorder_support import make_recorder


async def _take_turn(bridge: PydanticAIBridge) -> None:
    async for _ in bridge.invoke(AgentTurnInput.from_text("hi"), make_recorder()):
        pass


async def test_the_servers_of_the_session_join_those_of_the_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pydantic_ai, "_mcp_servers_to_toolsets", list)
    agent = FakeAgent()
    bridge = PydanticAIBridge(agent=agent, mcp_servers=["stdio://mine"])
    seen: list[list[Any] | None] = []

    for session_servers in ([], ["stdio://session", "stdio://mine"], []):
        inject_agent_runtime(bridge, mcp_servers=session_servers)
        await _take_turn(bridge)
        seen.append(agent.toolsets)

    assert seen == [["stdio://mine"], ["stdio://mine", "stdio://session"], ["stdio://mine"]]


async def test_toolsets_replace_the_servers_of_the_session() -> None:
    agent, toolset = FakeAgent(), object()
    bridge = PydanticAIBridge(agent=agent, toolsets=[toolset])
    inject_agent_runtime(bridge, mcp_servers=["sse://session-server"])

    await _take_turn(bridge)

    assert agent.toolsets == [toolset]


async def test_the_agents_of_a_graph_keep_their_toolsets_without_servers() -> None:
    pytest.importorskip("pydantic_ai")

    class GraphAgent:
        def override(self, *, toolsets: list[Any]) -> None:
            raise AssertionError(f"toolsets were replaced with {toolsets}")

    bridge = graph_bridge(agents=[GraphAgent()])
    inject_agent_runtime(bridge, mcp_servers=[])

    await _take_turn(bridge)


def test_servers_and_toolsets_exclude_each_other() -> None:
    with pytest.raises(BridgeInputError, match="either mcp_servers= or toolsets="):
        PydanticAIBridge(agent=object(), mcp_servers=["stdio://server"], toolsets=[object()])


def test_the_address_of_a_server_becomes_a_toolset() -> None:
    mcp = pytest.importorskip("pydantic_ai.mcp")
    if not hasattr(mcp, "MCPToolset"):
        pytest.skip("this PydanticAI has no MCPToolset")
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    agent = Agent(TestModel())
    bridge = PydanticAIBridge(agent=agent, mcp_servers=["stdio://server"])

    [toolset] = bridge._agent_run_kwargs(agent.iter, AgentTurnInput.from_text("hi"))["toolsets"]

    assert isinstance(toolset, mcp.MCPToolset)
