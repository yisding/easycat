"""MCP servers that EasyCat opens for the OpenAI Agents SDK bridge.

``mcp_servers=`` lists URIs, while the SDK takes connected server objects.
This module parses the URIs, builds the SDK's own server for each one, and
owns its connection for as long as the bridge needs it. A server object the
user built never comes through here: whoever built it connects and closes it.

An MCP client must be closed by the task that connected it, and each turn runs
in a new task. Every server therefore gets one background task that connects
it, waits for the close request, and closes it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from easycat._net import is_loopback_host
from easycat.integrations.agents._helpers import split_stdio_mcp_uri
from easycat.integrations.agents.base import BridgeConfigurationError
from easycat.runtime.scope import BackgroundTaskScope
from easycat.teardown_budgets import OPENAI_AGENTS_MCP_CLEANUP_TIMEOUT_S

if TYPE_CHECKING:
    from agents.mcp import MCPServer

logger = logging.getLogger(__name__)

_URL = re.compile(r"(?P<scheme>https?://)([^\s/?#'\"]*@)?(?P<host>[^\s/?#'\"]*)[^\s'\"]*")


@dataclass(frozen=True)
class MCPServerSpec:
    """One parsed MCP server URI."""

    uri: str
    # Named in errors, logs, and SDK traces. It leaves out command arguments
    # and everything in a URL past the host, because those can hold secrets.
    label: str
    sdk_class: str
    params: Mapping[str, Any]
    hint: str

    def build(self) -> MCPServer:
        """Return a new, unconnected SDK server."""
        from agents import mcp

        server_class = cast("Callable[..., MCPServer]", getattr(mcp, self.sdk_class))
        return server_class(params=dict(self.params), name=self.label)


def parse_mcp_servers(servers: Iterable[object]) -> tuple[list[Any], list[MCPServerSpec]]:
    """Split *servers* into the user's own SDK servers and parsed URIs."""
    user_servers: list[Any] = []
    specs: list[MCPServerSpec] = []
    for index, server in enumerate(servers):
        if isinstance(server, str):
            specs.append(_parse_uri(server, index))
        elif callable(getattr(server, "list_tools", None)):
            user_servers.append(server)
        else:
            raise BridgeConfigurationError(
                f"Invalid MCP server at index {index}: expected a URI string or an "
                f"OpenAI Agents SDK MCP server, got {type(server).__name__}."
            )
    return user_servers, specs


def _parse_uri(uri: str, index: int) -> MCPServerSpec:
    if uri.startswith("stdio://"):
        command, *args = split_stdio_mcp_uri(uri, index)
        return MCPServerSpec(
            uri=uri,
            label=f"stdio://{command}",
            sdk_class="MCPServerStdio",
            params={"command": command, "args": args},
            hint="Check that the command starts on its own.",
        )
    if uri.startswith(("http://", "https://")):
        return _url_spec(uri, index, url=uri, sdk_class="MCPServerStreamableHttp")
    if uri.startswith("sse://"):
        return _url_spec(uri, index, url=_sse_endpoint(uri, index), sdk_class="MCPServerSse")
    raise BridgeConfigurationError(
        f"Unsupported MCP server URI at index {index}. "
        "It must start with stdio://, sse://, http://, or https://."
    )


def _url_spec(uri: str, index: int, *, url: str, sdk_class: str) -> MCPServerSpec:
    scheme, host, port = _split_url(index, url)
    host = f"[{host}]" if ":" in host else host
    return MCPServerSpec(
        uri=uri,
        label=f"{scheme}://{host}" + (f":{port}" if port is not None else ""),
        sdk_class=sdk_class,
        params={"url": url},
        hint="Check that the server is running and reachable from this process.",
    )


def _sse_endpoint(uri: str, index: int) -> str:
    """Return the HTTP endpoint an ``sse://`` URI stands for.

    ``sse://`` does not say whether the connection is encrypted. Only a
    loopback host gets plain HTTP; any other host must ask for it by writing
    the endpoint out, as in ``sse://http://tools:8000/sse``.
    """
    rest = uri.removeprefix("sse://")
    if rest.startswith(("http://", "https://")):
        return rest
    url = f"https://{rest}"
    _, host, _ = _split_url(index, url)
    return f"http://{rest}" if is_loopback_host(host) else url


def _split_url(index: int, url: str) -> tuple[str, str, int | None]:
    # The errors leave out the URL and Python's own message, which quotes it:
    # in a mistyped URL, a password can end up where the port belongs.
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise BridgeConfigurationError(
            f"Invalid MCP server URI at index {index}: check its host and port"
        ) from None
    if not parts.hostname:
        raise BridgeConfigurationError(f"Invalid MCP server URI at index {index}: it has no host")
    return parts.scheme, parts.hostname, port


class _Connection:
    """One SDK server and the background task that connects and closes it."""

    def __init__(self, spec: MCPServerSpec, tasks: BackgroundTaskScope, task_name: str) -> None:
        self.server = spec.build()
        self._spec = spec
        self._close_requested = asyncio.Event()
        # Settles once with the reason the server is unavailable, or ``None``.
        self._outcome: asyncio.Future[Exception | None] = (
            asyncio.get_running_loop().create_future()
        )
        self._task = tasks.create_task(task_name, self._own())
        # A task cancelled before its first step never runs ``_own()``, so the
        # outcome of a cancelled connect is settled from out here.
        closed_early = RuntimeError("it was closed before it was ready")
        self._task.add_done_callback(lambda _: self._settle(closed_early))

    async def _own(self) -> None:
        from agents.mcp import MCPServerManager

        manager = MCPServerManager(
            [self.server],
            strict=True,
            suppress_cancelled_error=False,
            cleanup_timeout_seconds=OPENAI_AGENTS_MCP_CLEANUP_TIMEOUT_S,
        )
        try:
            async with manager:
                self._settle(None)
                await self._close_requested.wait()
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            if not self._settle(exc):
                logger.warning(
                    "MCP server %s did not close cleanly: %s", self._spec.label, _describe(exc)
                )

    def _settle(self, error: Exception | None) -> bool:
        if self._outcome.done():
            return False
        self._outcome.set_result(error)
        return True

    @property
    def usable(self) -> bool:
        """Whether the server is connected, or still connecting, on this loop."""
        return (
            not self._task.done()
            and not self._close_requested.is_set()
            and self._task.get_loop() is asyncio.get_running_loop()
            and not (self._outcome.done() and self._outcome.result() is not None)
        )

    async def ready(self) -> None:
        """Wait until connected.

        Cancelling the wait leaves the connection to finish in its own task, so
        a turn the user interrupts does not cost the next one a reconnect.
        """
        error = await asyncio.shield(self._outcome)
        if error is not None:
            raise BridgeConfigurationError(
                f"MCP server {self._spec.label} did not connect: {_describe(error)}. "
                f"{self._spec.hint} The next turn tries again."
            ) from None  # The journal records causes, and this one can hold a secret.

    def request_close(self) -> None:
        if self._task.get_loop() is not asyncio.get_running_loop():
            # The loop this server was opened on took the connection with it.
            return
        if self._outcome.done():
            self._close_requested.set()
        else:
            self._task.cancel()


class MCPConnections:
    """The connections one bridge has open, keyed by URI."""

    def __init__(self) -> None:
        self._open: dict[str, _Connection] = {}
        self._tasks = BackgroundTaskScope(name="mcp-connections")
        self._opened_count = 0

    async def connect(self, specs: Iterable[MCPServerSpec]) -> list[MCPServer]:
        """Return a connected server for each of *specs* and drop any others.

        A connection that is already open is reused, and one that failed is
        opened again. Raises :class:`BridgeConfigurationError` for the first
        server that does not connect.
        """
        wanted = {spec.uri: spec for spec in specs}
        for uri, connection in list(self._open.items()):
            if uri not in wanted or not connection.usable:
                self._open.pop(uri).request_close()
        for uri, spec in wanted.items():
            if uri not in self._open:
                self._opened_count += 1
                task_name = f"mcp-server-{self._opened_count}:{spec.label}"
                self._open[uri] = _Connection(spec, self._tasks, task_name)
        connections = [self._open[uri] for uri in wanted]
        for connection in connections:
            await connection.ready()
        return [connection.server for connection in connections]

    async def aclose(self) -> None:
        """Close every connection. A later :meth:`connect` opens new ones."""
        while self._open:
            self._open.popitem()[1].request_close()
        loop = asyncio.get_running_loop()
        tasks = [task for task in self._tasks.tasks() if task.get_loop() is loop]
        if tasks:
            await asyncio.wait(tasks)


def _describe(error: BaseException) -> str:
    """Return a one-line reason, looking inside the groups AnyIO wraps errors in.

    HTTP errors quote the URL. Like a label, the reason keeps only its host.
    """
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    if isinstance(error, TimeoutError) and not str(error):
        return "it did not answer in time"
    reason = _URL.sub(r"\g<scheme>\g<host>", str(error))
    return f"{type(error).__name__}: {reason}".rstrip(": .")
