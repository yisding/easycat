"""Call the Telnyx server over real connections, and see that no call stays open."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

pytest.importorskip("aiohttp")
pytest.importorskip("cryptography")

import aiohttp

from easycat import Session, VoiceApp
from easycat.telephony import TelephonyConfig, telnyx_client, telnyx_server
from easycat.telephony.session_actions import TelnyxSessionActionConfig
from easycat.telephony.telnyx_server import TelnyxServerConfig
from tests._sessions import make_app
from tests.telephony._fake_telnyx import CALL, FakeTelnyx, HalfASecond, report

pytestmark = pytest.mark.integration_socket


class CannotStart(HalfASecond):
    async def warmup(self) -> None:
        raise RuntimeError("invalid API key")


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Server:
    def __init__(self, port: int) -> None:
        self._url = f"http://127.0.0.1:{port}/telnyx"
        self.stop = asyncio.Event()

    async def webhook(self, event_type: str, call: str = CALL, **payload: Any) -> None:
        body = {"data": report(event_type, call_control_id=call, **payload)}
        async with aiohttp.ClientSession() as http, http.post(self._url, json=body) as response:
            assert response.status == 200


@pytest.fixture
async def telnyx(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeTelnyx]:
    port = free_port()
    async with FakeTelnyx(media_port=lambda: port) as telnyx:
        telnyx.port = port  # type: ignore[attr-defined]

        class Client(telnyx_client.TelnyxCallControlClient):
            def __init__(self, api_key: str, **options: Any) -> None:
                super().__init__(api_key, **{**options, "base_url": telnyx.api_url})

        monkeypatch.setattr(telnyx_client, "TelnyxCallControlClient", Client)
        yield telnyx


@pytest.fixture
async def serve(telnyx: FakeTelnyx) -> AsyncIterator[Any]:
    """Start a server: ``server = await serve(max_sessions=1)``."""
    running: list[tuple[Server, asyncio.Task[None]]] = []

    async def start(*, tts: Any = HalfASecond, per_session: Any = None, **settings: Any) -> Server:
        config = TelnyxServerConfig(
            host="127.0.0.1",
            port=free_port(),
            media_port=telnyx.port,  # type: ignore[attr-defined]
            stream_url="wss://voice.example.com",
            telnyx_api_key="KEY",
            unsafe_allow_unsigned_webhooks=True,
            **settings,
        )
        server = Server(config.port)
        ready = asyncio.Event()
        task = asyncio.create_task(
            telnyx_server.serve(
                make_app(tts=tts, greeting="Hello"),
                config,
                per_session=per_session,
                stop=server.stop,
                on_ready=ready.set,
            )
        )
        running.append((server, task))
        await ready.wait()
        return server

    yield start
    for server, task in running:
        server.stop.set()
        await task


def _another_app(_app: VoiceApp, _transport: Any) -> VoiceApp:
    return make_app(tts=HalfASecond, greeting="Hello")


def _session_of_another_app(_app: VoiceApp, transport: Any) -> Session:
    return make_app(tts=HalfASecond, greeting="Hello").session(transport)


def _own_actions_without_a_key(app: VoiceApp, _transport: Any) -> VoiceApp:
    actions = TelnyxSessionActionConfig(sms_from_number="+14155550100")
    return app.replace(telephony=TelephonyConfig(telnyx_actions=actions))


@pytest.mark.parametrize(
    "per_session", [None, _another_app, _session_of_another_app, _own_actions_without_a_key]
)
async def test_a_caller_talks_until_the_server_stops(
    telnyx: FakeTelnyx, serve: Any, per_session: Any
) -> None:
    """Telnyx keeps a call open when its audio stream closes, so the session has to end it."""
    server = await serve(per_session=per_session)
    await server.webhook("call.initiated", direction="incoming")
    await telnyx.person_answers()
    await until(lambda: telnyx.heard)

    server.stop.set()

    await until(lambda: telnyx.call_is_over)
    assert telnyx.commands == ["answer", "hangup"]


async def test_a_call_that_the_caller_ended_is_not_ended_again(
    telnyx: FakeTelnyx, serve: Any
) -> None:
    sessions: list[Session] = []

    def per_session(app: VoiceApp, transport: Any) -> Session:
        sessions.append(app.session(transport))
        return sessions[0]

    server = await serve(per_session=per_session)
    await server.webhook("call.initiated", direction="incoming")
    await telnyx.person_answers()
    await until(lambda: telnyx.heard)

    await telnyx.person_hangs_up()
    await until(lambda: sessions[0]._closed)

    assert telnyx.commands == ["answer"]
    assert telnyx.refused_commands == []


async def test_a_caller_hears_a_busy_line_when_the_server_is_full(
    telnyx: FakeTelnyx, serve: Any
) -> None:
    server = await serve(max_sessions=1)
    await server.webhook("call.initiated", direction="incoming")
    # The first call counts from now on, though its audio has not arrived yet.
    await server.webhook("call.initiated", call="v3:call-2", direction="incoming")

    assert telnyx.commands == ["answer", "reject"]

    # Telnyx repeats a webhook when it misses our response.
    await server.webhook("call.initiated", direction="incoming")
    assert telnyx.commands == ["answer", "reject", "answer"]


def _raise(*_args: Any) -> None:
    raise LookupError("no such customer")


@pytest.mark.parametrize(
    "broken", [{"tts": CannotStart}, {"per_session": _raise}], ids=["start", "per_session"]
)
async def test_a_call_without_a_session_ends(
    telnyx: FakeTelnyx, serve: Any, broken: dict[str, Any]
) -> None:
    server = await serve(**broken)
    await server.webhook("call.initiated", direction="incoming")

    await telnyx.person_answers()

    await until(lambda: telnyx.call_is_over)
    assert telnyx.commands == ["answer", "hangup"]


async def test_a_call_ends_when_its_audio_cannot_reach_the_server(
    telnyx: FakeTelnyx, serve: Any
) -> None:
    server = await serve()
    await server.webhook("call.initiated", direction="incoming")

    await server.webhook("streaming.failed", failure_reason="connection_failed")

    assert telnyx.commands == ["answer", "hangup"]


async def test_a_server_that_stops_ends_the_call_that_it_just_answered(
    telnyx: FakeTelnyx, serve: Any
) -> None:
    server = await serve()
    await server.webhook("call.initiated", direction="incoming")

    server.stop.set()

    await until(lambda: telnyx.call_is_over)
