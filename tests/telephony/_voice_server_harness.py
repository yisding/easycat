"""Fakes that drive a carrier voice server through one lifecycle without sockets."""

from __future__ import annotations

import asyncio
from types import ModuleType
from typing import Any
from unittest.mock import Mock

import pytest

from easycat.app import VoiceApp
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


class BotAgent:
    """An agent of the simplest kind that EasyCat runs."""

    async def run(self, text: str) -> str:
        return text


def install_every_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass the check of an app without the extras, where the test replaces what they bring."""
    for module in ("easycat.telephony._voice_server", "easycat.session._resolve"):
        monkeypatch.setattr(f"{module}.is_installed", lambda _name: True)


class ServerHarness:
    """Patches one carrier module's I/O seams and lets a test drive one lifecycle."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, carrier_module: ModuleType) -> None:
        self.web = FakeAiohttpWeb()
        self.media_server = FakeMediaServer()
        self.media_handler: Any = None
        self.serve_kwargs: dict[str, Any] = {}
        self.started = asyncio.Event()
        self.shutdown = asyncio.Event()
        self._carrier_module = carrier_module

        async def _fake_serve_ws(
            handler: Any, host: str, port: int, **kwargs: Any
        ) -> FakeMediaServer:
            self.media_handler = handler
            self.serve_kwargs = kwargs
            return self.media_server

        monkeypatch.setattr(carrier_module, "require_module", lambda *a, **k: self.web)
        monkeypatch.setattr(voice_server_module.websockets, "serve", _fake_serve_ws)

    async def serve(self, config: Any, per_session: Any = None) -> None:
        """Serve until ``shutdown`` is set. ``started`` is set once calls can come in."""
        await self._carrier_module.serve(
            VoiceApp(BotAgent),
            config,
            per_session=per_session,
            stop=self.shutdown,
            on_ready=self.started.set,
        )

    async def run(self, config: Any, body: Any, per_session: Any = None) -> None:
        """Start the server, await readiness, run ``body``, then shut down."""
        task = asyncio.ensure_future(self.serve(config, per_session))
        started = asyncio.ensure_future(self.started.wait())
        await asyncio.wait({task, started}, return_when=asyncio.FIRST_COMPLETED)
        started.cancel()
        try:
            if task.done():
                await task
            await body(self)
        finally:
            self.shutdown.set()
            await task


def capture_serve(monkeypatch: pytest.MonkeyPatch, carrier_module: ModuleType) -> dict[str, Any]:
    """Record what ``VoiceApp.run()`` hands to the server of ``carrier_module``."""
    captured: dict[str, Any] = {}

    async def _fake_serve(app: Any, config: Any, **settings: Any) -> None:
        captured.update(app=app, config=config, **settings)

    monkeypatch.setattr(carrier_module, "serve", _fake_serve)
    return captured
