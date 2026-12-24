"""Fakes that drive a carrier voice server through one lifecycle without sockets."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from types import ModuleType
from typing import Any
from unittest.mock import Mock

import pytest

from easycat.telephony import _voice_server as voice_server_module


class FakeAiohttpWeb:
    """Minimal aiohttp.web stand-in capturing POST routes and teardown calls."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.runner_cleaned = False
        self.site_stopped = False
        web = self

        class Response:
            def __init__(
                self,
                *,
                text: str = "",
                content_type: str = "text/plain",
                status: int = 200,
            ) -> None:
                self.text = text
                self.content_type = content_type
                self.status = status

        class _Router:
            add_get = Mock()

            def add_post(self, path: str, handler: Any) -> None:
                web.routes[path] = handler

        class Application:
            def __init__(self) -> None:
                self.router = _Router()
                self.middlewares: list[Any] = []

        class AppRunner:
            def __init__(self, app: Any) -> None:
                self.app = app

            async def setup(self) -> None:
                return None

            async def cleanup(self) -> None:
                web.runner_cleaned = True

        class TCPSite:
            def __init__(self, runner: Any, host: str, port: int) -> None:
                self.runner = runner

            async def start(self) -> None:
                return None

            async def stop(self) -> None:
                web.site_stopped = True

        self.Response = Response
        self.Application = Application
        self.AppRunner = AppRunner
        self.TCPSite = TCPSite
        self.middleware = lambda handler: handler


class FakeMediaServer:
    def __init__(self) -> None:
        self.closed = False
        self.close_connections: bool | None = None

    def close(self, close_connections: bool = True) -> None:
        self.closed = True
        self.close_connections = close_connections

    async def wait_closed(self) -> None:
        return None


class ServerHarness:
    """Patches one carrier module's I/O seams and lets a test drive one lifecycle."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        carrier_module: ModuleType,
        serve: Callable[[Any, Any], Awaitable[None]],
    ) -> None:
        self.web = FakeAiohttpWeb()
        self.media_server = FakeMediaServer()
        self.media_handler: Any = None
        self.serve_kwargs: dict[str, Any] = {}
        self._serve = serve
        self._started = asyncio.Event()
        self._shutdown = asyncio.Event()

        async def _fake_serve_ws(
            handler: Any, host: str, port: int, **kwargs: Any
        ) -> FakeMediaServer:
            self.media_handler = handler
            self.serve_kwargs = kwargs
            return self.media_server

        def _fake_shutdown_event() -> asyncio.Event:
            self._started.set()
            return self._shutdown

        monkeypatch.setattr(carrier_module, "require_module", lambda *a, **k: self.web)
        monkeypatch.setattr(voice_server_module.websockets, "serve", _fake_serve_ws)
        monkeypatch.setattr(voice_server_module, "create_shutdown_event", _fake_shutdown_event)

    async def run(self, factory: Any, config: Any, body: Any) -> None:
        """Start the server, await readiness, run ``body``, then shut down."""
        task = asyncio.ensure_future(self._serve(factory, config))
        await self._started.wait()
        try:
            await body(self)
        finally:
            self._shutdown.set()
            await task


def capture_delegation(
    monkeypatch: pytest.MonkeyPatch, carrier_module: ModuleType, serve_name: str
) -> dict[str, Any]:
    """Record the ``(factory, config)`` handed to *serve_name* by ``VoiceApp.run()``.

    ``asyncio.run`` drives the fake coroutine on a private loop, so no socket opens.
    """
    captured: dict[str, Any] = {}

    async def _fake_serve(factory: Any, config: Any) -> None:
        captured["factory"] = factory
        captured["config"] = config

    def _fake_asyncio_run(coro: Coroutine[Any, Any, None]) -> None:
        captured["asyncio_run_called"] = True
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(coro)
        finally:
            loop.close()

    monkeypatch.setattr(carrier_module, serve_name, _fake_serve)
    monkeypatch.setattr("asyncio.run", _fake_asyncio_run)
    return captured
