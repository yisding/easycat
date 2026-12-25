"""OpenAI's side of :mod:`easycat.tts._http_base`: its settings and its request."""

from __future__ import annotations

import os

import pytest

from easycat.tts.openai import OpenAITTS, OpenAITTSConfig
from tests.tts._harness import extract_audio_chunks, verify_pcm16_audio


@pytest.mark.parametrize("speed", [10.0, 0, -1, float("nan"), "fast", True])
def test_out_of_range_speed_rejected(speed: object) -> None:
    with pytest.raises(ValueError, match="speed"):
        OpenAITTSConfig(api_key="key", speed=speed)


@pytest.mark.parametrize("speed", [0.25, 4.0])
def test_speed_bounds_accepted(speed: float) -> None:
    assert OpenAITTSConfig(api_key="key", speed=speed).speed == speed


async def test_request_carries_the_settings() -> None:
    tts = OpenAITTS(OpenAITTSConfig(api_key="secret", model="tts-1-hd", voice="nova", speed=1.25))

    assert tts._speech_request("Hello") == {
        "url": "/audio/speech",
        "json": {
            "model": "tts-1-hd",
            "input": "Hello",
            "voice": "nova",
            "speed": 1.25,
            "response_format": "pcm",
        },
    }
    assert tts._client.headers["Authorization"] == "Bearer secret"
    assert tts._warmup_path == "/models"
    await tts.close()


@pytest.mark.integration_live
@pytest.mark.provider_openai
@pytest.mark.surface_tts
async def test_live_openai_tts() -> None:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        pytest.skip("OPENAI_API_KEY not set")

    tts = OpenAITTS(OpenAITTSConfig(api_key=api_key))
    try:
        events = [event async for event in tts.synthesize("Hello, this is a test.")]
        chunks = extract_audio_chunks(events)
        assert chunks
        assert verify_pcm16_audio(chunks)
    finally:
        await tts.close()
