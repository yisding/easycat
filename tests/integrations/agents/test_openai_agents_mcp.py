"""MCP servers through the OpenAI Agents bridge, with the SDK's real ``Runner``.

``ToolModel`` stands in for the model: it calls the first tool it is offered
and then repeats the tool's answer. The end-to-end tests run a real stdio MCP
server; the rest swap in ``FakeServer`` so a test can hold or fail a connect.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
import traceback
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest

pytest.importorskip("agents")

from agents import Agent, Model, ModelResponse
from agents.mcp import MCPServer, MCPServerSse, MCPServerStdio, MCPServerStreamableHttp
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseTextDeltaEvent,
)

from easycat import create_session, create_text_session
from easycat.cancel import CancelToken
from easycat.integrations.agents._openai_agents_mcp import (
    MCPConnections,
    MCPServerSpec,
    parse_mcp_servers,
)
from easycat.integrations.agents.base import AgentTurnInput, BridgeConfigurationError
from easycat.integrations.agents.openai_agents import OpenAIAgentsBridge
from easycat.runtime import InMemoryRingBuffer
from easycat.testing.scripted import scripted_turn_config
from tests.integrations.agents._recorder_support import make_recorder

_ORDERS = "stdio://orders"
_STOCK = "stdio://stock"

_REAL_SERVER = '''
import os
import sys

try:
    from mcp.server.mcpserver import MCPServer as Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as Server

with open(sys.argv[1], "a") as started:
    started.write(f"{os.getpid()}\\n")

server = Server("orders")


@server.tool()
def order_status(order_id: str) -> str:
    """Look up an order."""
    return f"order {order_id} shipped"


server.run()
'''


class ToolModel(Model):
    """Call the first offered tool, or hand off, then say what the tool returned."""

    def __init__(self) -> None:
        self.offered: list[list[str]] = []
        self.inputs: list[Any] = []
        self._call_ids: set[str] = set()

    async def get_response(self, *args: Any, **kwargs: Any) -> ModelResponse:
        raise NotImplementedError

    async def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[Any],
        model_settings: Any,
        tools: list[Any],
        output_schema: Any,
        handoffs: list[Any],
        tracing: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        self.offered.append([tool.name for tool in tools])
        self.inputs.append(input)
        last = input[-1] if isinstance(input, list) else {}
        if last.get("type") == "function_call_output" and last["call_id"] in self._call_ids:
            output: Any = self._message(str(last["output"]))
            yield self._delta(str(last["output"]))
        elif handoffs or tools:
            call_id = f"call-{uuid4().hex}"
            self._call_ids.add(call_id)
            output = ResponseFunctionToolCall(
                call_id=call_id,
                name=handoffs[0].tool_name if handoffs else tools[0].name,
                arguments="{}" if handoffs else '{"order_id": "42"}',
                type="function_call",
            )
        else:
            output = self._message("no tools")
            yield self._delta("no tools")
        yield ResponseCompletedEvent(
            response=Response(
                id=f"resp-{len(self.offered)}",
                created_at=0.0,
                model="tool-model",
                object="response",
                output=[output],
                parallel_tool_calls=False,
                tool_choice="auto",
                tools=[],
                status="completed",
            ),
            sequence_number=1,
            type="response.completed",
        )

    def _delta(self, text: str) -> ResponseTextDeltaEvent:
        return ResponseTextDeltaEvent(
            content_index=0,
            delta=text,
            item_id="msg",
            logprobs=[],
            output_index=0,
            sequence_number=0,
            type="response.output_text.delta",
        )

    def _message(self, text: str) -> ResponseOutputMessage:
        return ResponseOutputMessage(
            id="msg",
            content=[ResponseOutputText(annotations=[], text=text, type="output_text")],
            role="assistant",
            status="completed",
            type="message",
        )


class FakeServer(MCPServer):
    """An SDK server that offers one tool, named after the server."""

    def __init__(self, name: str, *, error: Exception | None = None) -> None:
        super().__init__()
        self._name = name
        self.error = error
        self.may_connect = asyncio.Event()
        self.may_connect.set()
        self.connecting = asyncio.Event()
        self.connected_by: asyncio.Task[Any] | None = None
        self.cleaned_by: asyncio.Task[Any] | None = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def is_open(self) -> bool:
        return self.connected_by is not None and self.cleaned_by is None

    async def connect(self) -> None:
        self.connecting.set()
        await self.may_connect.wait()
        if self.error is not None:
            raise self.error
        self.connected_by = asyncio.current_task()

    async def cleanup(self) -> None:
        self.cleaned_by = asyncio.current_task()

    async def list_tools(self, *args: Any, **kwargs: Any) -> list[Any]:
        from mcp.types import Tool

        if not self.is_open:
            raise RuntimeError(f"{self._name} is not connected")
        tool = {"name": f"{self._name}_tool", "inputSchema": {"type": "object", "properties": {}}}
        return [Tool.model_validate(tool)]

    async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
        from mcp.types import CallToolResult

        content = [{"type": "text", "text": f"{self._name} answered"}]
        return CallToolResult.model_validate({"content": content})

    async def list_prompts(self) -> Any:
        raise NotImplementedError

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        raise NotImplementedError


class OpenedServers:
    """Every fake server EasyCat opened, in order, and what the next one does."""

    def __init__(self) -> None:
        self.servers: list[FakeServer] = []
        self.errors: list[Exception] = []
        self.hold_connects = False
        self._any = asyncio.Event()

    def build(self, spec: MCPServerSpec) -> FakeServer:
        error = self.errors.pop(0) if self.errors else None
        server = FakeServer(spec.uri.removeprefix("stdio://"), error=error)
        if self.hold_connects:
            server.may_connect.clear()
        self.servers.append(server)
        self._any.set()
        return server

    async def first_connecting(self) -> FakeServer:
        await self._any.wait()
        await self.servers[0].connecting.wait()
        return self.servers[0]


@pytest.fixture(autouse=True)
def _no_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> Iterator[OpenedServers]:
    servers = OpenedServers()
    monkeypatch.setattr(MCPServerSpec, "build", lambda spec: servers.build(spec))
    yield servers
    assert not [server.name for server in servers.servers if server.is_open]


def _agent(model: Model | None = None, **options: Any) -> Agent:
    return Agent(name="Orders", instructions="Help.", model=model or ToolModel(), **options)


async def _say(
    bridge: OpenAIAgentsBridge, text: str, cancel_token: CancelToken | None = None
) -> str:
    events = bridge.invoke(AgentTurnInput.from_text(text), make_recorder(), cancel_token)
    return [event.text async for event in events][-1]


def _stdio_uri(*command: str) -> str:
    return "stdio://" + quote(shlex.join(command))


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ── A real stdio server ─────────────────────────────────────────────


@pytest.fixture
def real_server(tmp_path: Path) -> tuple[str, Callable[[], list[int]]]:
    """A server URI, and a function listing the pid of every process it started."""
    script = tmp_path / "orders server.py"
    script.write_text(_REAL_SERVER)
    started = tmp_path / "started"

    def pids() -> list[int]:
        return [int(line) for line in started.read_text().split()] if started.exists() else []

    return _stdio_uri(sys.executable, str(script), str(started)), pids


@pytest.mark.integration_local
async def test_session_calls_a_real_stdio_server_and_stops_it(
    real_server: tuple[str, Callable[[], list[int]]],
) -> None:
    uri, pids = real_server
    model = ToolModel()
    agent = _agent(model)

    async with create_text_session(agent=agent, mcp_servers=[uri]) as session:
        assert "order 42 shipped" in await session.send_text("Where is order 42?")
        assert "order 42 shipped" in await session.send_text("And now?")
        [pid] = pids()
        assert _is_running(pid)

    assert not _is_running(pid)
    assert model.offered[0] == ["order_status"]
    assert agent.mcp_servers == []

    async with create_text_session(agent=agent) as session:
        assert await session.send_text("Where is order 42?") == "no tools"
    assert pids() == [pid]


@pytest.mark.integration_local
async def test_real_command_that_does_not_start_is_reported() -> None:
    uri = _stdio_uri("/nonexistent/orders-server", "--token=secret")

    async with create_text_session(agent=_agent(), mcp_servers=[uri]) as session:
        with pytest.raises(BridgeConfigurationError) as caught:
            await session.send_text("Where is order 42?")

    message = str(caught.value)
    assert "stdio:///nonexistent/orders-server did not connect: FileNotFoundError" in message
    assert "secret" not in message


# ── Connection lifetime ─────────────────────────────────────────────


async def test_error_leaves_out_what_may_be_secret(opened: OpenedServers) -> None:
    url = "https://user:secret@tools.example:8443/secret?token=secret"
    opened.errors = [ConnectionError(f"401 Unauthorized for url '{url}'")]
    journal = InMemoryRingBuffer(capacity=100)
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[url])

    with pytest.raises(BridgeConfigurationError) as caught:
        async for _ in bridge.invoke(AgentTurnInput.from_text("one"), make_recorder(journal)):
            pass
    await bridge.aclose()

    assert "401 Unauthorized for url 'https://tools.example:8443'" in str(caught.value)
    recorded = [repr(record) for record in journal.read()]
    assert any("401 Unauthorized" in record for record in recorded)
    assert not any("secret" in record for record in recorded)


async def test_one_task_connects_once_and_closes(opened: OpenedServers) -> None:
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS])

    assert "orders answered" in await asyncio.create_task(_say(bridge, "one"))
    assert "orders answered" in await asyncio.create_task(_say(bridge, "two"))
    await asyncio.create_task(bridge.aclose())

    [server] = opened.servers
    assert server.connected_by is server.cleaned_by is not None


async def test_bridge_can_be_used_again_after_closing(opened: OpenedServers) -> None:
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS])

    await _say(bridge, "one")
    await bridge.aclose()
    assert "orders answered" in await _say(bridge, "two")
    await bridge.aclose()

    assert len(opened.servers) == 2


async def test_failed_connect_is_raised_and_the_next_turn_retries(opened: OpenedServers) -> None:
    opened.errors = [ExceptionGroup("transport", [OSError("refused")])]
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS])

    with pytest.raises(BridgeConfigurationError, match="stdio://orders did not connect: OSError"):
        await _say(bridge, "one")
    assert "orders answered" in await _say(bridge, "two")
    await bridge.aclose()

    assert len(opened.servers) == 2


async def test_one_failed_server_does_not_reconnect_the_others(opened: OpenedServers) -> None:
    opened.errors = [OSError("refused")]
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS, _STOCK])

    with pytest.raises(BridgeConfigurationError):
        await _say(bridge, "one")
    await _say(bridge, "two")
    await bridge.aclose()

    assert [server.name for server in opened.servers] == ["orders", "stock", "orders"]


async def test_cancelled_turn_leaves_the_connection_for_the_next_one(
    opened: OpenedServers,
) -> None:
    opened.hold_connects = True
    model = ToolModel()
    bridge = OpenAIAgentsBridge(_agent(model), mcp_servers=[_ORDERS])

    turn = asyncio.create_task(_say(bridge, "Where is order 42?"))
    server = await opened.first_connecting()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    server.may_connect.set()

    assert "orders answered" in await _say(bridge, "I mean order 43.")
    assert [item["content"] for item in model.inputs[0]] == [
        "Where is order 42?",
        "I mean order 43.",
    ]
    await bridge.aclose()
    assert opened.servers == [server]


async def test_cancelled_turn_reaches_a_conversation_the_provider_stores(
    opened: OpenedServers,
) -> None:
    model = ToolModel()
    bridge = OpenAIAgentsBridge(_agent(model))
    await _say(bridge, "Hello.")

    opened.hold_connects = True
    bridge.configure_runtime(mcp_servers=[_ORDERS])
    turn = asyncio.create_task(_say(bridge, "Where is order 42?"))
    server = await opened.first_connecting()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    server.may_connect.set()

    await _say(bridge, "I mean order 43.")
    assert [item["content"] for item in model.inputs[1]] == [
        "Where is order 42?",
        "I mean order 43.",
    ]
    calls = len(model.inputs)
    await _say(bridge, "Thanks.")
    assert [item["content"] for item in model.inputs[calls]] == ["Thanks."]
    await bridge.aclose()


async def test_barge_in_while_connecting_starts_no_model_request(opened: OpenedServers) -> None:
    opened.hold_connects = True
    model = ToolModel()
    bridge = OpenAIAgentsBridge(_agent(model), mcp_servers=[_ORDERS])
    token = CancelToken()

    turn = asyncio.create_task(_say(bridge, "Where is order 42?", token))
    server = await opened.first_connecting()
    token.cancel()
    server.may_connect.set()

    assert await turn == ""
    assert model.inputs == []
    await bridge.aclose()


async def test_closing_while_connecting_cleans_up(opened: OpenedServers) -> None:
    opened.hold_connects = True
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS])

    turn = asyncio.create_task(_say(bridge, "one"))
    server = await opened.first_connecting()
    await bridge.aclose()

    with pytest.raises(BridgeConfigurationError, match="closed before it was ready"):
        await turn
    assert server.cleaned_by is not None


async def test_closing_before_the_connect_starts_does_not_hang(opened: OpenedServers) -> None:
    connections = MCPConnections()
    _, specs = parse_mcp_servers([_ORDERS])

    waiting = asyncio.create_task(connections.connect(specs))
    closing = asyncio.create_task(connections.aclose())

    with pytest.raises(BridgeConfigurationError, match="closed before it was ready"):
        await asyncio.wait_for(waiting, timeout=5)
    await closing
    assert opened.servers[0].connected_by is None


async def test_warmup_connects_before_the_first_turn(opened: OpenedServers) -> None:
    config = scripted_turn_config(agent=_agent())
    config.mcp_servers = [_ORDERS]
    session = create_session(config)

    async with session:
        [server] = opened.servers
        assert server.is_open

    assert not server.is_open


@pytest.mark.parametrize("failure", ["error", "slow"])
async def test_warmup_does_not_fail_or_wait_long_for_a_server(
    opened: OpenedServers, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(
        "easycat.integrations.agents.openai_agents._OPENAI_AGENTS_WARMUP_TIMEOUT_SECONDS", 0.05
    )
    if failure == "error":
        opened.errors = [OSError("refused")]
    opened.hold_connects = failure == "slow"
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS])

    await bridge.warmup()
    for server in opened.servers:
        server.may_connect.set()
    assert "orders answered" in await _say(bridge, "one")
    await bridge.aclose()

    assert len(opened.servers) == (2 if failure == "error" else 1)


async def test_rolled_back_warmup_closes_the_servers(opened: OpenedServers) -> None:
    bridge = OpenAIAgentsBridge(_agent(), mcp_servers=[_ORDERS])

    await bridge.warmup()
    await bridge.rollback_warmup()

    assert not opened.servers[0].is_open


async def test_agent_replaced_during_a_session_has_its_servers_closed(
    opened: OpenedServers,
) -> None:
    async with create_text_session(agent=_agent(), mcp_servers=[_ORDERS]) as session:
        await session.send_text("one")
        session.agent = _agent()
        assert "orders answered" in await session.send_text("two")

    assert [server.is_open for server in opened.servers] == [False, False]


# ── Which servers a turn can use ────────────────────────────────────


async def test_servers_the_user_built_are_kept_and_never_managed(opened: OpenedServers) -> None:
    mine, passed_in = FakeServer("mine"), FakeServer("passed")
    await mine.connect()
    await passed_in.connect()
    own_servers = [mine]
    model = ToolModel()
    agent = _agent(model, mcp_servers=own_servers)
    bridge = OpenAIAgentsBridge(agent, mcp_servers=[passed_in, mine])

    async with create_text_session(agent=bridge) as session:
        await session.send_text("one")
    async with create_text_session(agent=bridge, mcp_servers=[_ORDERS]) as session:
        await session.send_text("two")

    assert model.offered[0] == ["mine_tool", "passed_tool"]
    assert model.offered[2] == ["mine_tool", "passed_tool", "orders_tool"]
    assert mine.is_open and passed_in.is_open
    assert agent.mcp_servers is own_servers
    assert own_servers == [mine]


async def test_later_session_does_not_see_an_earlier_sessions_servers(
    opened: OpenedServers,
) -> None:
    model = ToolModel()
    bridge = OpenAIAgentsBridge(_agent(model))

    for mcp_servers in ([_ORDERS], [_STOCK], []):
        async with create_text_session(agent=bridge, mcp_servers=mcp_servers) as session:
            await session.send_text("hello")

    assert model.offered[::2] == [["orders_tool"], ["stock_tool"], []]
    assert [server.name for server in opened.servers] == ["orders", "stock"]


async def test_changed_list_closes_servers_that_left_it(opened: OpenedServers) -> None:
    bridge = OpenAIAgentsBridge(_agent())
    bridge.configure_runtime(mcp_servers=[_ORDERS, _STOCK])
    await _say(bridge, "one")

    bridge.configure_runtime(mcp_servers=[_STOCK, _STOCK])
    await _say(bridge, "two")
    orders, stock = opened.servers
    await bridge.aclose()

    assert orders.cleaned_by is not None
    assert stock.cleaned_by is not None
    assert len(opened.servers) == 2


async def test_sessions_sharing_an_agent_do_not_share_servers(opened: OpenedServers) -> None:
    model = ToolModel()
    agent = _agent(model)

    async with (
        create_text_session(agent=agent, mcp_servers=[_ORDERS]) as first,
        create_text_session(agent=agent, mcp_servers=[_STOCK]) as second,
        create_text_session(agent=agent) as third,
    ):
        answers = await asyncio.gather(*(s.send_text("hi") for s in (first, second, third)))

    assert "orders answered" in answers[0]
    assert "stock answered" in answers[1]
    assert answers[2] == "no tools"
    assert ["orders_tool", "stock_tool"] not in model.offered


async def test_agent_reached_by_handoff_keeps_its_own_servers(opened: OpenedServers) -> None:
    billing_server = FakeServer("billing")
    await billing_server.connect()
    billing_model = ToolModel()
    billing = Agent(name="Billing", model=billing_model, mcp_servers=[billing_server])
    front = _agent(handoffs=[billing])

    async with create_text_session(agent=front, mcp_servers=[_ORDERS]) as session:
        assert "billing answered" in await session.send_text("one")
        assert "billing answered" in await session.send_text("two")

    assert billing_model.offered[0] == ["billing_tool"]
    assert billing_model.offered[2] == ["billing_tool", "orders_tool"]
    assert billing.mcp_servers == [billing_server]
    assert front.mcp_servers == []


# ── URIs ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("uri", "server_class", "params"),
    [
        (
            "stdio://npx -y 'my%20server' --root=/data",
            MCPServerStdio,
            {"command": "npx", "args": ["-y", "my server", "--root=/data"]},
        ),
        ("stdio:///opt/orders", MCPServerStdio, {"command": "/opt/orders", "args": []}),
        ("http://tools/mcp", MCPServerStreamableHttp, {"url": "http://tools/mcp"}),
        ("https://tools/mcp?k=1", MCPServerStreamableHttp, {"url": "https://tools/mcp?k=1"}),
        ("sse://localhost:4000/sse", MCPServerSse, {"url": "http://localhost:4000/sse"}),
        ("sse://[::1]:4000/sse", MCPServerSse, {"url": "http://[::1]:4000/sse"}),
        ("sse://tools.example/sse", MCPServerSse, {"url": "https://tools.example/sse"}),
        ("sse://http://tools:4000/sse", MCPServerSse, {"url": "http://tools:4000/sse"}),
    ],
)
def test_each_scheme_builds_the_sdk_server(
    uri: str, server_class: type[MCPServer], params: dict[str, Any]
) -> None:
    [], [spec] = parse_mcp_servers([uri])

    assert type(spec.build()) is server_class
    assert spec.params == params


def test_label_leaves_out_what_may_be_secret() -> None:
    _, [url, command] = parse_mcp_servers(
        ["https://user:secret@tools.example:8443/secret?token=secret", "stdio://orders --secret"]
    )

    assert url.label == "https://tools.example:8443"
    assert command.label == "stdio://orders"
    assert "secret" not in url.build().name


@pytest.mark.parametrize(
    ("server", "reason"),
    [
        ("stdio://", "index 0: missing command"),
        ("stdio://'unclosed", "Invalid stdio MCP server URI at index 0"),
        ("http://", "has no host"),
        ("sse:///sse", "has no host"),
        ("https://tools:port/mcp", "Invalid MCP server URI at index 0"),
        ("ftp://tools", "Unsupported MCP server URI at index 0"),
        (object(), "expected a URI string or an OpenAI Agents SDK MCP server, got object"),
    ],
)
def test_bad_server_is_rejected_when_the_bridge_is_built(server: object, reason: str) -> None:
    with pytest.raises(BridgeConfigurationError, match=reason):
        OpenAIAgentsBridge(_agent(), mcp_servers=[server])


@pytest.mark.parametrize(
    "uri",
    [
        "stdio://'orders --token=secret",
        "https://user:secret/x@tools.example/mcp",
        "https:///mcp?token=secret",
        "ftp://user:secret@tools",
        "secret",
    ],
)
def test_bad_uri_is_not_repeated_in_the_error(uri: str) -> None:
    with pytest.raises(BridgeConfigurationError, match="index 0") as caught:
        OpenAIAgentsBridge(_agent(), mcp_servers=[uri])

    assert "secret" not in "".join(traceback.format_exception(caught.value)).split("Error: ")[-1]
    assert caught.value.__cause__ is None


def test_bad_uri_is_rejected_when_the_session_is_created() -> None:
    with pytest.raises(BridgeConfigurationError, match="missing command"):
        create_text_session(agent=_agent(), mcp_servers=["stdio://"])
