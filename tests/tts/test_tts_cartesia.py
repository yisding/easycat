"""What only Cartesia does. ``test_context_providers.py`` has what it shares with ElevenLabs."""

from __future__ import annotations

import os
from typing import Any

import pytest

from easycat.events import Error, ErrorStage, EventBus, TTSEventType
from easycat.tts.cartesia import CartesiaTTS, CartesiaTTSConfig
from tests.tts._context_socket import CARTESIA, ContextSocket, say, speaking
from tests.tts._harness import extract_audio_chunks, verify_pcm16_audio


@pytest.mark.parametrize(
    ("field", "values"),
    [("speed", [2.0]), ("volume", [0.1]), ("context_queue_maxsize", [0, -1, True, 1.5])],
)
def test_a_setting_that_cartesia_refuses_is_refused_here(field: str, values: list[Any]) -> None:
    for value in values:
        with pytest.raises(ValueError, match=field):
            CartesiaTTSConfig(api_key="k", **{field: value})


async def test_the_request_has_the_text_and_the_settings() -> None:
    socket = ContextSocket(CARTESIA, [CARTESIA.done])
    async with speaking(CARTESIA, socket, model="sonic-turbo", voice="voice-abc") as provider:
        await say(provider, "Hello world")

    [request] = socket.sent
    context_id = request.pop("context_id")
    assert len(context_id) >= 32
    assert request == {
        "model_id": "sonic-turbo",
        "transcript": "Hello world",
        "voice": {"mode": "id", "id": "voice-abc"},
        "language": "en",
        "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24000},
        "continue": False,
        "add_timestamps": True,
    }


@pytest.mark.parametrize(
    ("settings", "added"),
    [
        (
            {"speed": 1.2, "emotion": "excited"},
            {"generation_config": {"speed": 1.2, "emotion": "excited"}},
        ),
        ({"max_buffer_delay_ms": 500}, {"max_buffer_delay_ms": 500}),
    ],
)
def test_an_optional_setting_is_sent_only_when_it_is_set(
    settings: dict[str, Any], added: dict[str, Any]
) -> None:
    plain = CartesiaTTS(CartesiaTTSConfig(api_key="k"))._build_request("hi", "ctx-1")
    request = CartesiaTTS(CartesiaTTSConfig(api_key="k", **settings))._build_request("hi", "ctx-1")

    assert request == {**plain, **added}


async def test_audio_that_says_done_is_the_last() -> None:
    audio = CARTESIA.audio(b"\x01\x00")
    socket = ContextSocket(CARTESIA, [audio, audio | {"done": True}, audio])
    async with speaking(CARTESIA, socket) as provider:
        assert await say(provider) == b"\x01\x00" * 2


async def test_word_times_become_markers() -> None:
    times = {"words": ["hello", "world"], "start": [0.0, 0.4], "end": [0.3, 0.7]}
    socket = ContextSocket(
        CARTESIA, [{"type": "timestamps", "word_timestamps": times}, CARTESIA.done]
    )
    async with speaking(CARTESIA, socket) as provider:
        [event] = [event async for event in provider.synthesize("hello world")]

    assert (event.type, event.markers) == (TTSEventType.MARKERS, [times])


async def test_an_error_goes_to_the_event_bus_and_ends_the_text() -> None:
    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, errors.append)
    error = {
        "type": "error",
        "code": "invalid_voice",
        "title": "Invalid voice",
        "message": "voice_id not found",
        "status_code": 400,
        "done": True,
    }
    async with speaking(CARTESIA, ContextSocket(CARTESIA, [error]), event_bus=bus) as provider:
        assert await say(provider) == b""

    [event] = errors
    assert (event.stage, event.provider) == (ErrorStage.TTS, "cartesia")
    assert "voice_id not found" in str(event.exception)
    assert {"code=invalid_voice", "status_code=400"} <= set(event.exception.__notes__)


@pytest.mark.integration_live
@pytest.mark.provider_cartesia
@pytest.mark.surface_tts
async def test_live_cartesia_tts() -> None:
    api_key = os.environ.get("CARTESIA_API_KEY")
    if not api_key:
        pytest.skip("CARTESIA_API_KEY not set")

    provider = CartesiaTTS(CartesiaTTSConfig(api_key=api_key))
    try:
        events = [event async for event in provider.synthesize("Hello, this is a test.")]
    finally:
        await provider.close()

    assert verify_pcm16_audio(extract_audio_chunks(events))
