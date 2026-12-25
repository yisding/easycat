"""What only ElevenLabs does.

What it shares with Cartesia is in ``test_context_providers.py``, and what it shares with OpenAI
over HTTP in ``test_http_tts.py``.
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from easycat.events import Error, EventBus, TTSEventType
from easycat.tts import create_tts
from easycat.tts.elevenlabs import ElevenLabsHTTPTTS, ElevenLabsTTS, ElevenLabsTTSConfig
from tests.tts._context_socket import ELEVENLABS, ContextSocket, say, speaking
from tests.tts._harness import extract_audio_chunks, verify_pcm16_audio

_AUDIO = ELEVENLABS.audio(b"\x01\x00")
_SETTINGS = {"stability": 0.4, "similarity_boost": 0.6, "style": 0.3, "use_speaker_boost": False}

# ── Settings ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("context_queue_maxsize", [0, -1, True, 1.5]),
        ("sample_rate", [8000, 48000]),
        ("inactivity_timeout", [0, 600]),
        ("apply_text_normalization", ["sometimes"]),
        ("stability", [5.0, float("nan")]),
        ("similarity_boost", [-1.0, float("inf")]),
        ("style", [1.5]),
    ],
)
def test_a_setting_that_elevenlabs_refuses_is_refused_here(field: str, values: list[Any]) -> None:
    for value in values:
        with pytest.raises(ValueError, match=f"{field} must be"):
            ElevenLabsTTSConfig(api_key="k", **{field: value})


@pytest.mark.parametrize("value", [0.0, 1.0])
def test_the_voice_settings_go_from_0_to_1(value: float) -> None:
    config = ElevenLabsTTSConfig(api_key="k", stability=value, similarity_boost=value, style=value)
    assert config.stability == config.similarity_boost == config.style == value


# ── Which way a model speaks ─────────────────────────────────────


@pytest.mark.parametrize("model", ["eleven_v3", "eleven_v4_turbo"])
async def test_the_newer_models_speak_over_http(model: str) -> None:
    provider = create_tts("elevenlabs", api_key="k", model=model)
    assert type(provider) is ElevenLabsHTTPTTS
    await provider.close()


def test_the_websocket_provider_names_the_http_one() -> None:
    with pytest.raises(ValueError, match=r"Use create_tts\(\) or ElevenLabsHTTPTTS"):
        ElevenLabsTTS(ElevenLabsTTSConfig(api_key="k", model="eleven_v3"))


async def test_an_http_request_has_the_text_and_the_settings() -> None:
    tts = ElevenLabsHTTPTTS(
        ElevenLabsTTSConfig(
            api_key="secret",
            voice="voice-1",
            model="eleven_v3",
            sample_rate=16000,
            apply_text_normalization="on",
            **_SETTINGS,
        )
    )

    assert tts._speech_request("Hello") == {
        "url": "/text-to-speech/voice-1/stream",
        "params": {"output_format": "pcm_16000"},
        "json": {
            "text": "Hello",
            "model_id": "eleven_v3",
            "voice_settings": _SETTINGS,
            "apply_text_normalization": "on",
        },
    }
    assert str(tts._client.base_url) == "https://api.elevenlabs.io/v1/"
    assert tts._client.headers["xi-api-key"] == "secret"
    assert tts._warmup_path == "/voices/voice-1"
    await tts.close()


# ── Over the WebSocket ───────────────────────────────────────────


async def test_the_address_of_the_socket_has_the_settings_of_the_audio() -> None:
    provider = ElevenLabsTTS(
        ElevenLabsTTSConfig(
            api_key="k", voice="voice-1", inactivity_timeout=25, apply_text_normalization="on"
        )
    )
    socket = MagicMock(return_value=ContextSocket(ELEVENLABS, [ELEVENLABS.done]))
    with patch("easycat.tts._websocket_base.ReconnectingWebSocket", socket):
        await say(provider)
        await provider.close()

    address, _, query = socket.call_args.kwargs["url"].partition("?")
    assert address == "wss://api.elevenlabs.io/v1/text-to-speech/voice-1/multi-stream-input"
    assert {"inactivity_timeout=25", "auto_mode=true", "apply_text_normalization=on"} <= set(
        query.split("&")
    )


@pytest.mark.parametrize("sample_rate", [16000, 22050, 24000, 44100])
def test_the_audio_is_asked_for_at_the_rate_of_the_config(sample_rate: int) -> None:
    provider = ElevenLabsTTS(ElevenLabsTTSConfig(api_key="k", sample_rate=sample_rate))
    assert provider._source_format.sample_rate == sample_rate
    assert f"&output_format=pcm_{sample_rate}&" in provider._multi_stream_url()


@pytest.mark.parametrize("settings", [{}, _SETTINGS], ids=["defaults", "own settings"])
async def test_a_text_goes_out_in_four_frames(settings: dict[str, Any]) -> None:
    socket = ContextSocket(ELEVENLABS, [ELEVENLABS.done])
    async with speaking(ELEVENLABS, socket, **settings) as provider:
        await say(provider, "Test")
        context_id = socket.contexts()["Test"]

        assert socket.sent == [
            {
                "text": " ",
                "context_id": context_id,
                "voice_settings": settings
                or {
                    "stability": 0.5,
                    "similarity_boost": 0.75,
                    "style": 0.0,
                    "use_speaker_boost": True,
                },
            },
            {"text": "Test", "context_id": context_id},
            {"text": "", "context_id": context_id},
            {"context_id": context_id, "close_context": True},
        ]
    assert socket.sent[-1] == {"close_socket": True}


@pytest.mark.parametrize("done", ["isFinal", "is_final"])
async def test_both_spellings_of_the_last_frame_count(done: str) -> None:
    async with speaking(ELEVENLABS, ContextSocket(ELEVENLABS, [_AUDIO, {done: True}])) as provider:
        assert await say(provider) == b"\x01\x00"


async def test_character_times_become_markers() -> None:
    times = {"chars": ["H", "i"], "charStartTimesMs": [0, 100]}
    socket = ContextSocket(ELEVENLABS, [_AUDIO, {"alignment": times}, ELEVENLABS.done])
    async with speaking(ELEVENLABS, socket) as provider:
        events = [event async for event in provider.synthesize("Hi")]

    assert [event.type for event in events] == [TTSEventType.AUDIO, TTSEventType.MARKERS]
    assert events[1].markers == [times]


async def test_an_error_goes_to_the_event_bus_and_ends_the_text() -> None:
    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, errors.append)
    error = {"error": "quota_exceeded", "message": "You have no characters left"}
    async with speaking(ELEVENLABS, ContextSocket(ELEVENLABS, [error]), event_bus=bus) as provider:
        assert await say(provider) == b""

    assert [str(event.exception) for event in errors] == [
        "ElevenLabs TTS error: You have no characters left"
    ]


async def test_an_error_that_names_no_context_goes_to_the_event_bus() -> None:
    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, errors.append)
    answer = ['{"message": "quota exceeded"}', _AUDIO, ELEVENLABS.done]
    async with speaking(ELEVENLABS, ContextSocket(ELEVENLABS, answer), event_bus=bus) as provider:
        assert await say(provider) == b"\x01\x00"

    assert ["quota exceeded" in str(event.exception) for event in errors] == [True]


@pytest.mark.integration_live
@pytest.mark.provider_elevenlabs
@pytest.mark.surface_tts
@pytest.mark.parametrize("model", ["eleven_flash_v2_5", "eleven_v3"])
async def test_live_elevenlabs_tts(model: str) -> None:
    api_key = os.environ.get("ELEVENLABS_API_KEY")
    if not api_key:
        pytest.skip("ELEVENLABS_API_KEY not set")

    provider = create_tts("elevenlabs", api_key=api_key, model=model)
    try:
        events = [event async for event in provider.synthesize("Hello, this is a test.")]
    finally:
        await provider.close()

    assert verify_pcm16_audio(extract_audio_chunks(events))
