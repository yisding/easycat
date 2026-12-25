"""Cartesia and ElevenLabs, which speak several texts at once over one socket.

What only one of them does is in ``test_tts_cartesia.py`` and ``test_tts_elevenlabs.py``. How the
socket is shared is in ``test_multi_context_ws.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from easycat.audio.format import PCM16_MONO_24K
from easycat.events import Error, ErrorStage, EventBus, TTSEventType
from easycat.session._session import Session
from tests.session._session_core_helpers import _full_config
from tests.tts._context_socket import (
    CARTESIA,
    DROP,
    ELEVENLABS,
    RECONNECT,
    ContextSocket,
    Dialect,
    say,
    speaking,
)

_PCM = b"\x01\x00" * 120


@pytest.fixture(params=[CARTESIA, ELEVENLABS], ids=lambda dialect: dialect.name)
def dialect(request: pytest.FixtureRequest) -> Dialect:
    return request.param


@pytest.fixture
def answer(dialect: Dialect) -> list[Any]:
    """A short text, spoken to its end."""
    return [dialect.audio(_PCM), dialect.done]


async def _start(text: str, provider: Any, socket: ContextSocket) -> asyncio.Task[bytes]:
    """Start to speak, and wait until the server has the whole request."""
    task = asyncio.create_task(say(provider, text))
    async with asyncio.timeout(1):
        while text not in socket.contexts():  # noqa: ASYNC110 - the fake has no event for it
            await asyncio.sleep(0)
    return task


# ── Connecting ───────────────────────────────────────────────────


async def test_every_text_uses_the_socket_of_the_warmup(
    dialect: Dialect, answer: list[Any]
) -> None:
    socket = ContextSocket(dialect, answer)
    async with speaking(dialect, socket) as provider:
        await provider.warmup()
        assert socket.sent == []

        assert await say(provider, "first") == _PCM
        assert await say(provider, "second") == _PCM

        contexts = socket.contexts()
        assert set(contexts) == {"first", "second"}
        assert contexts["first"] != contexts["second"]
        assert all(len(context) >= 32 for context in contexts.values())
        assert not socket.closed
    assert socket.closed


async def test_a_failed_connection_ends_the_text(dialect: Dialect) -> None:
    socket = ContextSocket(dialect, connect=AsyncMock(side_effect=RuntimeError("no route")))
    async with speaking(dialect, socket) as provider:
        with pytest.raises(RuntimeError, match="no route"):
            await say(provider)
        assert not provider.is_active


async def test_a_failed_warmup_leaves_the_connection_to_the_first_text(
    dialect: Dialect, answer: list[Any]
) -> None:
    broken = ContextSocket(dialect, connect=AsyncMock(side_effect=RuntimeError("no route")))
    async with speaking(dialect, broken, ContextSocket(dialect, answer)) as provider:
        await provider.warmup()
        assert broken.closed
        assert await say(provider) == _PCM


async def test_a_warmup_ends_in_time_also_when_the_socket_tries_forever(
    dialect: Dialect, answer: list[Any]
) -> None:
    hanging = ContextSocket(dialect, connect=asyncio.Event().wait)
    settings = {"reconnect_max_retries": -1, "warmup_timeout_s": 0.01}
    async with speaking(dialect, hanging, ContextSocket(dialect, answer), **settings) as provider:
        await asyncio.wait_for(provider.warmup(), timeout=1)
        assert hanging.closed
        assert await say(provider) == _PCM


async def test_a_session_takes_over_the_tasks_of_a_warm_provider(
    dialect: Dialect, answer: list[Any]
) -> None:
    socket = ContextSocket(dialect, answer)
    async with speaking(dialect, socket) as provider:
        await provider.warmup()
        own = provider._runtime_scope
        assert own.parent is None

        session = Session(_full_config(tts=provider))

        scope = provider._runtime_scope
        assert scope.parent is session._runtime_scope
        assert provider._mgr._runtime_scope is scope
        assert own.tasks() == ()
        assert provider._mgr._reader_task in scope.tasks("tts_receive_loop")
        await session.stop(force=True)
        assert socket.closed


async def test_close_can_be_called_again_after_it_failed(
    dialect: Dialect, answer: list[Any]
) -> None:
    socket = ContextSocket(dialect, answer)
    socket.close = AsyncMock(side_effect=[RuntimeError("could not close"), None])
    async with speaking(dialect, socket) as provider:
        await say(provider)
        with pytest.raises(RuntimeError, match="could not close"):
            await provider.close()
        assert provider._runtime_scope is not None

        await provider.close()
        assert provider._runtime_scope is None
        assert socket.close.await_count == 2


# ── Audio ────────────────────────────────────────────────────────


async def test_the_audio_keeps_its_order_and_has_the_output_format(dialect: Dialect) -> None:
    parts = [dialect.audio(bytes([number, 0])) for number in range(3)]
    async with speaking(dialect, ContextSocket(dialect, [*parts, dialect.done])) as provider:
        events = [event async for event in provider.synthesize("hello")]

    assert [event.audio.data for event in events] == [b"\x00\x00", b"\x01\x00", b"\x02\x00"]
    assert {event.audio.format for event in events} == {PCM16_MONO_24K}


async def test_a_frame_can_end_in_the_middle_of_a_sample(dialect: Dialect) -> None:
    pcm = bytes(range(64))
    parts = [dialect.audio(part) for part in (pcm[:5], pcm[5:32], pcm[32:])]
    async with speaking(dialect, ContextSocket(dialect, [*parts, dialect.done])) as provider:
        assert await say(provider) == pcm


async def test_the_end_of_the_text_is_not_lost_in_the_resampler(
    dialect: Dialect, answer: list[Any]
) -> None:
    socket = ContextSocket(dialect, answer)
    async with speaking(dialect, socket, sample_rate=44_100) as provider:
        audio = await say(provider)
    assert len(audio) // 2 == round(120 * 24_000 / 44_100)


async def test_frames_that_are_no_json_object_are_ignored(
    dialect: Dialect, answer: list[Any]
) -> None:
    socket = ContextSocket(dialect, ['"pong"', "no json", b"\x00\x01", *answer])
    async with speaking(dialect, socket) as provider:
        assert await say(provider) == _PCM
        assert not socket.closed


async def test_two_texts_at_once_do_not_mix_their_audio(dialect: Dialect) -> None:
    socket = ContextSocket(dialect, [])
    async with speaking(dialect, socket) as provider:
        first = await _start("first", provider, socket)
        second = await _start("second", provider, socket)
        contexts = socket.contexts()

        socket.push(contexts["first"], dialect.audio(b"\x01"))
        socket.push(contexts["second"], dialect.audio(b"\x02\x00"))
        socket.push(contexts["first"], dialect.audio(b"\x00"), dialect.done)
        socket.push(contexts["second"], dialect.done)

        assert await asyncio.gather(first, second) == [b"\x01\x00", b"\x02\x00"]
        assert provider._context_audio_states == {}


# ── A connection that drops ──────────────────────────────────────


async def test_a_new_connection_speaks_the_text_from_the_start(dialect: Dialect) -> None:
    """Half a sample of the lost connection must not shift the new audio by one byte."""
    part = dialect.audio(b"\x01\x00\x02")
    socket = ContextSocket(dialect, [part, RECONNECT], [part, dialect.done])
    async with speaking(dialect, socket) as provider:
        assert await say(provider) == b"\x01\x00" * 2

    end = next(index for index, frame in enumerate(socket.sent) if dialect.ends_request(frame)) + 1
    assert socket.sent[end : 2 * end] == socket.sent[:end]


async def test_a_lost_connection_is_an_error_and_not_the_end_of_the_text(
    dialect: Dialect,
) -> None:
    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, errors.append)
    events = []
    socket = ContextSocket(dialect, [dialect.audio(_PCM), DROP])

    async with speaking(dialect, socket, event_bus=bus) as provider:
        with pytest.raises(ConnectionError, match="closed mid-stream"):
            async for event in provider.synthesize("hello"):
                events.append(event)
        assert not provider.is_active

    assert len(events) == 1
    assert [(error.stage, error.provider) for error in errors] == [(ErrorStage.TTS, dialect.name)]


# ── Cancelling ───────────────────────────────────────────────────


@pytest.mark.parametrize("verb", ["cancel", "stop"])
async def test_cancel_and_stop_end_the_text_and_keep_the_socket(
    dialect: Dialect, verb: str
) -> None:
    socket = ContextSocket(dialect, [dialect.audio(_PCM)] * 10)
    async with speaking(dialect, socket) as provider:
        events = []
        async for event in provider.synthesize("hello"):
            events.append(event)
            await getattr(provider, verb)()
            assert not provider.is_active

        assert provider.is_cancelled is (verb == "cancel")
        assert len(events) == 1
        assert socket.cancelled() == [socket.contexts()["hello"]]
        assert not socket.closed


async def test_cancel_reaches_the_text_that_is_still_going(dialect: Dialect) -> None:
    socket = ContextSocket(dialect, [])
    async with speaking(dialect, socket) as provider:
        first = await _start("first", provider, socket)
        second = await _start("second", provider, socket)
        contexts = socket.contexts()
        socket.push(contexts["first"], dialect.done)
        await first
        assert not second.done()
        before = socket.cancelled()  # ElevenLabs closes a context that is done in the same way.

        await provider.cancel()

        assert socket.cancelled()[len(before) :] == [contexts["second"]]
        await asyncio.wait_for(second, timeout=1)


@pytest.mark.parametrize("how", ["the consumer stops", "the task is cancelled"])
async def test_a_text_that_nobody_listens_to_is_cancelled(dialect: Dialect, how: str) -> None:
    socket = ContextSocket(dialect, [dialect.audio(_PCM)])
    async with speaking(dialect, socket) as provider:
        stream = provider.synthesize("hello")
        await anext(stream)
        if how == "the consumer stops":
            await stream.aclose()
        else:
            waiting = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting

        assert socket.cancelled() == [socket.contexts()["hello"]]
        assert not socket.closed
        assert not provider.is_active


async def test_the_next_text_does_not_bring_back_a_cancelled_one(dialect: Dialect) -> None:
    """The resampler still holds the end of the first text when the second one starts."""
    socket = ContextSocket(dialect, [dialect.audio(_PCM * 8), dialect.done])
    async with speaking(dialect, socket, sample_rate=44_100) as provider:
        cancelled, successor = provider.synthesize("cancelled"), provider.synthesize("successor")
        assert (await anext(cancelled)).type == TTSEventType.AUDIO

        await provider.cancel()
        assert (await anext(successor)).type == TTSEventType.AUDIO
        assert not provider.is_cancelled

        with pytest.raises(StopAsyncIteration):
            await anext(cancelled)
        await successor.aclose()


async def test_a_cancel_that_cannot_be_sent_closes_the_socket(dialect: Dialect) -> None:
    socket = ContextSocket(dialect, [dialect.audio(_PCM)])
    async with speaking(dialect, socket) as provider:
        async for event in provider.synthesize("hello"):
            assert event.type == TTSEventType.AUDIO
            socket.send = AsyncMock(side_effect=RuntimeError("broken pipe"))
            await provider.cancel()
        assert socket.closed
