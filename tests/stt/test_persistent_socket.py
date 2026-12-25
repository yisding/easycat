"""Deepgram Nova and OpenAI Realtime keep one socket open for the whole call."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import Any

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import Error, EventBus, STTEventType
from easycat.reconnecting_ws import ReconnectConfig
from easycat.stt._persistent_base import PersistentWebSocketSTT
from easycat.stt.deepgram import DeepgramSTT, DeepgramSTTConfig
from easycat.stt.openai_realtime import OpenAIRealtimeSTT, OpenAIRealtimeSTTConfig
from tests.stt._fake_socket import FakeServer, FakeSocket, Message, until

AUDIO = AudioChunk(data=b"\x01\x00" * 1600, format=PCM16_MONO_16K)


class NovaSocket(FakeSocket):
    """Deepgram answers "Finalize" with the final transcript."""

    error = '{"type": "Error", "description": "late error"}'

    def __init__(self) -> None:
        super().__init__(answer=self._reply)
        self.commits = 0
        self.answers = True

    def final(self, text: str) -> Message:
        channel = {"alternatives": [{"transcript": text}]}
        return {"type": "Results", "is_final": True, "from_finalize": True, "channel": channel}

    def _reply(self, message: Any) -> Iterable[Message]:
        if message == {"type": "Finalize"}:
            self.commits += 1
            if self.answers:
                yield self.final(f"turn {self.commits}")


class RealtimeSocket(FakeSocket):
    """OpenAI answers a commit with the final transcript."""

    error = '{"type": "error", "error": {"message": "late error"}}'

    def __init__(self) -> None:
        super().__init__(answer=self._reply)
        self.commits = 0
        self.answers = True

    def final(self, text: str) -> Message:
        kind = "conversation.item.input_audio_transcription.completed"
        return {"type": kind, "transcript": text}

    def _reply(self, message: Any) -> Iterable[Message]:
        if message["type"] == "session.update":
            yield {"type": "session.updated"}
        if message["type"] == "input_audio_buffer.commit":
            self.commits += 1
            if self.answers:
                yield self.final(f"turn {self.commits}")


def _nova(server: FakeServer, bus: EventBus | None = None) -> DeepgramSTT:
    return DeepgramSTT(DeepgramSTTConfig(api_key="k", ws_connect=server, event_bus=bus))


def _realtime(server: FakeServer, bus: EventBus | None = None) -> OpenAIRealtimeSTT:
    return OpenAIRealtimeSTT(
        OpenAIRealtimeSTTConfig(api_key="k", ws_connect=server, event_bus=bus)
    )


Socket = NovaSocket | RealtimeSocket
Build = Callable[..., PersistentWebSocketSTT]
both = pytest.mark.parametrize(
    ("build", "socket_type"),
    [
        pytest.param(_nova, NovaSocket, id="deepgram-nova"),
        pytest.param(_realtime, RealtimeSocket, id="openai-realtime"),
    ],
)


async def finals(stt: PersistentWebSocketSTT) -> list[str]:
    return [event.text async for event in stt.events() if event.type is STTEventType.FINAL]


async def one_turn(stt: PersistentWebSocketSTT) -> list[str]:
    await stt.start_stream()
    await stt.send_audio(AUDIO)
    await stt.end_stream()
    return await finals(stt)


@both
async def test_one_socket_serves_all_turns(build: Build, socket_type: type[Socket]) -> None:
    socket = socket_type()
    stt = build(server := FakeServer(socket))

    await stt.warmup()
    assert [await one_turn(stt), await one_turn(stt)] == [["turn 1"], ["turn 2"]]

    assert len(server.urls) == 1
    assert socket.close_code is None
    await stt.aclose()
    assert socket.close_code == 1000


@both
async def test_a_dead_socket_is_replaced(
    build: Build, socket_type: type[Socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_retries(**settings: Any) -> ReconnectConfig:
        return ReconnectConfig(max_retries=0, **settings)

    monkeypatch.setattr("easycat.stt._websocket_base.ReconnectConfig", no_retries)
    dead, alive = socket_type(), socket_type()
    server = FakeServer(dead)
    stt = build(server)
    await stt.warmup()
    dead.drop()
    await until(lambda: stt._receive_task is not None and stt._receive_task.done())

    server.sockets = (dead, alive)
    assert await one_turn(stt) == ["turn 1"]
    await stt.aclose()


@both
async def test_a_failed_warmup_does_not_stop_the_call(
    build: Build, socket_type: type[Socket], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise ConnectionError("no network yet")

    stt = build(FakeServer(socket_type()))
    with monkeypatch.context() as network:
        network.setattr(stt, "_connect_websocket", refuse)
        network.setattr(stt, "_close_active_websocket", refuse)
        await stt.warmup()

    assert await one_turn(stt) == ["turn 1"]
    await stt.aclose()


@both
async def test_closing_finishes_the_turn_first(build: Build, socket_type: type[Socket]) -> None:
    socket, next_socket = socket_type(), socket_type()
    stt = build(FakeServer(socket, next_socket))
    await stt.start_stream()
    await stt.send_audio(AUDIO)

    await stt.aclose()

    assert await finals(stt) == ["turn 1"]
    assert socket.close_code == 1000
    assert await one_turn(stt) == ["turn 1"]  # On a new socket.
    await stt.aclose()
    assert next_socket.close_code == 1000


@both
async def test_closing_an_idle_provider_commits_nothing(
    build: Build, socket_type: type[Socket]
) -> None:
    socket = socket_type()
    stt = build(FakeServer(socket))
    await stt.warmup()

    await stt.aclose()
    await stt.aclose()

    assert socket.close_code == 1000
    assert socket.commits == 0


@both
async def test_a_stream_cannot_start_on_the_closing_socket(
    build: Build, socket_type: type[Socket]
) -> None:
    socket, next_socket = socket_type(), socket_type()
    socket.answers = False
    stt = build(server := FakeServer(socket, next_socket))
    await stt.start_stream()
    await stt.send_audio(AUDIO)
    closing = asyncio.create_task(stt.aclose())
    await until(lambda: socket.commits == 1)

    # The new stream waits for its turn, and gets it between the two steps of aclose().
    starting = asyncio.create_task(stt.start_stream())
    await asyncio.sleep(0)
    socket.push(socket.final("the last words"))
    await closing
    with pytest.raises(RuntimeError, match="closing"):
        await starting
    assert len(server.urls) == 1

    assert await one_turn(stt) == ["turn 1"]
    await stt.aclose()


@both
async def test_closing_waits_until_the_last_error_is_delivered(
    build: Build, socket_type: type[Socket]
) -> None:
    class ErrorOnClose(socket_type):  # type: ignore[misc, valid-type]
        def hang_up(self) -> None:
            self.push(self.error)
            super().hang_up()

    delivered: list[Error] = []

    async def slow_subscriber(event: Error) -> None:
        await asyncio.sleep(0.02)
        delivered.append(event)

    bus = EventBus()
    bus.subscribe(Error, slow_subscriber)
    stt = build(FakeServer(ErrorOnClose()), bus)
    await stt.warmup()

    await stt.aclose()

    (error,) = delivered
    assert "late error" in str(error.exception)
