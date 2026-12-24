"""The settings all speech configs share reach each WebSocket provider's request."""

from __future__ import annotations

from dataclasses import fields
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from easycat._provider_registry import stt_tts_catalogs
from easycat.stt.factory import create_stt
from easycat.tts.factory import create_tts

_BASE_URL = "wss://proxy.example/speech"


def _query(url: str) -> dict[str, str]:
    assert url.startswith(_BASE_URL)
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


def test_every_speech_config_uses_the_shared_field_names() -> None:
    other_spellings = {"model_id", "voice_id", "ws_url", "ws_base_url", "realtime_sample_rate"}
    for catalog in stt_tts_catalogs():
        for name, spec in catalog.specs.items():
            names = {field.name for field in fields(spec.config_cls)}
            assert {"api_key", "model", "base_url", "event_bus"} <= names, name
            assert not names & other_spellings, name


@pytest.mark.parametrize(
    ("provider", "url_method", "expected"),
    [
        (
            "deepgram",
            "_build_url",
            {"model": "acme-1", "language": "de", "sample_rate": "8000"},
        ),
        (
            "elevenlabs",
            "_build_ws_url",
            {"model_id": "acme-1", "language_code": "de", "audio_format": "pcm_8000"},
        ),
        (
            "cartesia",
            "_build_url",
            {"model": "acme-1", "language": "de", "sample_rate": "8000"},
        ),
    ],
)
def test_stt_settings_reach_the_connection_url(
    provider: str, url_method: str, expected: dict[str, str]
) -> None:
    stt: Any = create_stt(
        f"{provider}/acme-1", api_key="k", language="de", sample_rate=8000, base_url=_BASE_URL
    )

    query = _query(getattr(stt, url_method)())

    assert expected.items() <= query.items()


def test_a_model_option_wins_over_the_model_in_the_name() -> None:
    stt: Any = create_stt("deepgram/acme-1", api_key="k", model="acme-2")

    assert "model=acme-2&" in stt._build_url()


def test_deepgram_tts_settings_reach_the_connection_url() -> None:
    tts: Any = create_tts("deepgram/acme-1", api_key="k", sample_rate=8000, base_url=_BASE_URL)

    query = _query(tts._build_url())

    assert {"model": "acme-1", "sample_rate": "8000"}.items() <= query.items()


def test_elevenlabs_tts_settings_reach_the_connection_url() -> None:
    tts: Any = create_tts(
        "elevenlabs/acme-1", api_key="k", voice="sam", sample_rate=16000, base_url=_BASE_URL
    )

    url = tts._multi_stream_url()

    assert urlsplit(url).path == "/speech/text-to-speech/sam/multi-stream-input"
    assert {"model_id": "acme-1", "output_format": "pcm_16000"}.items() <= _query(url).items()


def test_cartesia_tts_settings_reach_the_socket_and_the_request() -> None:
    tts: Any = create_tts(
        "cartesia/acme-1",
        api_key="k",
        voice="sam",
        language="de",
        sample_rate=8000,
        base_url=_BASE_URL,
    )

    request = tts._build_request("hello", "ctx-1")

    assert tts._build_multi_ws(None)._url == _BASE_URL
    assert request["model_id"] == "acme-1"
    assert request["voice"] == {"mode": "id", "id": "sam"}
    assert request["language"] == "de"
    assert request["output_format"]["sample_rate"] == 8000
