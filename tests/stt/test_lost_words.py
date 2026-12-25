"""What a caller said reaches the agent, also when the connection to the STT server fails.

Every streaming provider passes the same tests. A provider gets a partial transcript, and
then its connection drops, dies or ends before the final transcript arrives.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Self

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import Error, EventBus, STTEvent, STTEventType
from easycat.reconnecting_ws import ReconnectConfig
from easycat.stt import create_stt
from easycat.stt.cartesia import CartesiaSTTConfig
from easycat.stt.deepgram import DeepgramSTTConfig
from easycat.stt.elevenlabs import ElevenLabsSTTConfig
from easycat.stt.factory import _CATALOG
from easycat.stt.openai_realtime import OpenAIRealtimeSTTConfig
from tests.stt._fake_socket import FakeServer, FakeSocket, Message, until

WAIT_S = 0.05
AUDIO = AudioChunk(data=b"\x01\x00" * 1600, format=PCM16_MONO_16K)

PARTIAL, FINAL = STTEventType.PARTIAL, STTEventType.FINAL


@dataclass(frozen=True)
class Provider:
    """How one provider's server says things."""

    name: str
    config: Callable[..., Any]
    partial: Callable[[str], Message]
    final: Callable[[str], Message]
    answer: Callable[[Any], Iterable[Message]] | None = None

    def __str__(self) -> str:
        return self.name

    def socket(self) -> FakeSocket:
        return FakeSocket(answer=self.answer)


def _nova(text: str, is_final: bool) -> Message:
    channel = {"alternatives": [{"transcript": text}]}
    return {"type": "Results", "is_final": is_final, "channel": channel}


def _openai_answer(message: Any) -> Iterable[Message]:
    if message["type"] == "session.update":
        yield {"type": "session.updated"}


_OPENAI = "conversation.item.input_audio_transcription."

FLUX = Provider(
    "flux",
    lambda **kw: DeepgramSTTConfig(model="flux-general-en", **kw),
    lambda text: {"type": "TurnInfo", "event": "Update", "transcript": text},
    lambda text: {"type": "TurnInfo", "event": "EndOfTurn", "transcript": text},
)
INK_2 = Provider(
    "ink-2",
    lambda **kw: CartesiaSTTConfig(model="ink-2", **kw),
    lambda text: {"type": "transcript", "text": text, "is_final": False},
    lambda text: {"type": "transcript", "text": text, "is_final": True},
)
SCRIBE = Provider(
    "scribe",
    lambda **kw: ElevenLabsSTTConfig(**kw),
    lambda text: {"message_type": "partial_transcript", "text": text},
    lambda text: {"message_type": "committed_transcript", "text": text},
)
NOVA = Provider(
    "nova",
    lambda **kw: DeepgramSTTConfig(**kw),
    lambda text: _nova(text, False),
    lambda text: _nova(text, True),
)
INK_WHISPER = Provider(
    "ink-whisper",
    lambda **kw: CartesiaSTTConfig(model="ink-whisper", **kw),
    INK_2.partial,
    INK_2.final,
)
SCRIBE_MANUAL = Provider(
    "scribe-manual",
    lambda **kw: ElevenLabsSTTConfig(commit_strategy="manual", **kw),
    SCRIBE.partial,
    SCRIBE.final,
)
REALTIME = Provider(
    "openai-realtime",
    lambda **kw: OpenAIRealtimeSTTConfig(**kw),
    lambda text: {"type": f"{_OPENAI}delta", "delta": text},
    lambda text: {"type": f"{_OPENAI}completed", "transcript": text},
    answer=_openai_answer,
)

THE_SERVER_ENDS_TURNS = [FLUX, INK_2, SCRIBE]
EASYCAT_ENDS_TURNS = [NOVA, INK_WHISPER, SCRIBE_MANUAL, REALTIME]


class Call:
    """One stream over connections that the test controls."""

    def __init__(self, provider: Provider, connections: int = 2, **settings: Any) -> None:
        self.provider = provider
        self.sockets = [provider.socket() for _ in range(connections)]
        self.errors: list[Error] = []
        bus = EventBus()
        bus.subscribe(Error, self.errors.append)
        config = provider.config(
            api_key="k",
            ws_connect=FakeServer(*self.sockets),
            event_bus=bus,
            **{"final_transcript_timeout_s": WAIT_S, **settings},
        )
        self.stt = create_stt(config)
        self.heard: list[STTEvent] = []
        self._reader: asyncio.Task[None] | None = None

    @property
    def ends_turns(self) -> bool:
        return "native_endpointing" in _CATALOG.capabilities_for_config(self.stt._config)

    async def __aenter__(self) -> Self:
        await self.stt.start_stream()
        self._reader = asyncio.create_task(self._read())
        return self

    async def __aexit__(self, *_exc: object) -> None:
        close = getattr(self.stt, "aclose", self.stt.close)
        await close()
        assert self._reader is not None
        await self._reader

    async def _read(self) -> None:
        async for event in self.stt.events():
            self.heard.append(event)

    async def wait_for(self, count: int) -> None:
        await until(lambda: len(self.heard) >= count)

    async def say_and_drop(self, text: str) -> None:
        """Send a partial transcript, and lose the connection before the final."""
        await self.stt.send_audio(AUDIO)
        self.sockets[0].push(self.provider.partial(text))
        await self.wait_for(1)
        self.sockets[0].drop()
        await until(lambda: self.stt._latest_partial is None)

    @property
    def transcript(self) -> list[tuple[Any, ...]]:
        """The events, and for a final whether it ends the caller's turn."""
        return [
            (e.type, e.text) if e.type is PARTIAL else (e.type, e.text, e.ends_turn)
            for e in self.heard
        ]


@pytest.fixture(params=THE_SERVER_ENDS_TURNS, ids=str)
async def call(request: pytest.FixtureRequest) -> AsyncIterator[Call]:
    async with Call(request.param) as call:
        assert call.ends_turns
        yield call


async def test_speech_after_a_reconnect_continues_the_turn(call: Call) -> None:
    await call.say_and_drop("I would like to")
    assert call.transcript == [(PARTIAL, "I would like to")]  # We do not know yet.

    call.sockets[1].push(call.provider.partial("book a table"))
    await call.wait_for(3)
    await asyncio.sleep(2 * WAIT_S)

    assert call.transcript == [
        (PARTIAL, "I would like to"),
        (FINAL, "I would like to", False),
        (PARTIAL, "book a table"),
    ]


async def test_a_final_after_a_reconnect_follows_the_first_words(call: Call) -> None:
    await call.say_and_drop("I would like to")

    call.sockets[1].push(call.provider.final("book a table"))
    await call.wait_for(3)

    assert call.transcript[1:] == [
        (FINAL, "I would like to", False),
        (FINAL, "book a table", True),
    ]


async def test_silence_after_a_reconnect_ends_the_turn(call: Call) -> None:
    """The new server has heard nothing, so it will never end the turn."""
    await call.say_and_drop("what time is it")
    call.sockets[1].push(call.provider.final(""))  # A segment with only silence in it.

    await call.wait_for(2)

    assert call.transcript[1:] == [(FINAL, "what time is it", True)]


async def test_ending_the_stream_after_a_reconnect_emits_the_words_once(call: Call) -> None:
    await call.say_and_drop("cut off")

    await call.stt.end_stream()
    await asyncio.sleep(2 * WAIT_S)

    assert call.transcript[1:] == [(FINAL, "cut off", True)]


@pytest.mark.parametrize("provider", EASYCAT_ENDS_TURNS, ids=str)
async def test_a_reconnect_finishes_the_segment_when_easycat_ends_the_turn(
    provider: Provider,
) -> None:
    async with Call(provider) as call:
        assert not call.ends_turns
        await call.say_and_drop("before")
        await call.wait_for(2)
        call.sockets[1].push(provider.final("after"))
        await call.wait_for(3)

    assert call.transcript == [
        (PARTIAL, "before"),
        (FINAL, "before", False),
        (FINAL, "after", True),
    ]


@pytest.mark.parametrize("provider", [INK_2, SCRIBE], ids=str)
async def test_a_reconnect_after_a_commit_finishes_the_segment(provider: Provider) -> None:
    """EasyCat has asked for the final, so it waits for these words and ends the turn itself."""
    async with Call(provider, final_transcript_timeout_s=5.0) as call:
        call.sockets[0].push(provider.partial("a segment"))
        await call.wait_for(1)
        await call.stt.send_audio(AUDIO)
        assert await call.stt.commit_segment()
        call.sockets[0].drop()
        await call.wait_for(2)

    assert call.transcript == [(PARTIAL, "a segment"), (FINAL, "a segment", False)]


@pytest.mark.parametrize("provider", [*THE_SERVER_ENDS_TURNS, *EASYCAT_ENDS_TURNS], ids=str)
async def test_a_reconnect_without_words_emits_nothing(provider: Provider) -> None:
    async with Call(provider) as call:
        await call.stt.send_audio(AUDIO)
        call.sockets[0].drop()
        call.sockets[1].push(provider.partial("hello"))
        await call.wait_for(1)
        assert call.transcript == [(PARTIAL, "hello")]


@pytest.mark.parametrize("provider", [*THE_SERVER_ENDS_TURNS, *EASYCAT_ENDS_TURNS], ids=str)
async def test_the_words_survive_when_the_server_does_not_come_back(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_retries(**settings: Any) -> ReconnectConfig:
        return ReconnectConfig(max_retries=0, **settings)

    monkeypatch.setattr("easycat.stt._websocket_base.ReconnectConfig", no_retries)
    async with Call(provider, connections=1) as call:
        await call.say_and_drop("is anybody there")
        await call.wait_for(2)

    assert call.transcript == [
        (PARTIAL, "is anybody there"),
        (FINAL, "is anybody there", True),
    ]
    assert [error.code for error in call.errors] == ["EASYCAT_E304", "EASYCAT_E305"]


@pytest.mark.parametrize("provider", [FLUX, INK_2, INK_WHISPER], ids=str)
async def test_the_words_survive_when_the_stream_ends_without_a_final(provider: Provider) -> None:
    async with Call(provider) as call:
        call.sockets[0].push(provider.partial("one more thing"))
        await call.wait_for(1)
        await call.stt.end_stream()

    assert call.transcript == [(PARTIAL, "one more thing"), (FINAL, "one more thing", True)]


@pytest.mark.parametrize("provider", [FLUX, INK_2, INK_WHISPER], ids=str)
async def test_the_end_waits_for_the_last_words_of_the_server(provider: Provider) -> None:
    """The server has yet to write down the audio that it got just before the goodbye."""
    async with Call(provider) as call:
        socket = call.sockets[0]
        hang_up = socket.hang_up

        def answer_and_hang_up() -> None:
            socket.push(provider.final("one last thing"))
            hang_up()

        later = asyncio.get_running_loop().call_later
        socket.hang_up = lambda: later(0.02, answer_and_hang_up)  # type: ignore[method-assign]
        await call.stt.end_stream()

    assert call.transcript == [(FINAL, "one last thing", True)]
