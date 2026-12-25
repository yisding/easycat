"""The audio of a turn over HTTP: WAV downloads and waveform images."""

from __future__ import annotations

import io
import struct
import wave

import pytest

pytest.importorskip("aiohttp")

from easycat.debugger._audio import MAX_ANALYZED_BYTES
from easycat.debugger._sources import _bundle_source

from ._server_helpers import (
    _build_voice_bundle,
    answered_turn,
    audio_record,
    debugger_client,
    recording,
)


@pytest.mark.parametrize("track", ["tts", "mic"])
async def test_download_is_a_wav_file_with_the_audio_of_the_turn(tmp_path, track: str) -> None:
    source = _bundle_source(await _build_voice_bundle(tmp_path))
    async with debugger_client(source) as client:
        response = await client.get(f"/api/audio/concat/{answered_turn(source)}?track={track}")
        body = await response.read()
    assert response.status == 200
    assert response.content_type == "audio/wav"
    assert response.headers["Content-Length"] == str(len(body))
    with wave.open(io.BytesIO(body)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16_000, 1, 2)
        spoken = wav.readframes(wav.getnframes())
    if track == "tts":
        assert spoken == b"\x11\x22" * 160 + b"\x33\x44" * 160
    else:
        assert spoken and not any(spoken)


async def test_download_has_no_size_limit() -> None:
    source = recording(
        [audio_record(1, "tts_frame", "long")], {"long": bytes(MAX_ANALYZED_BYTES + 2)}
    )
    async with debugger_client(source) as client:
        response = await client.get("/api/audio/concat/t1")
        assert response.status == 200
        assert response.content_length == MAX_ANALYZED_BYTES + 2 + 44


@pytest.mark.parametrize(
    ("query", "size"),
    [
        ("w=120&h=40", (120, 40)),
        ("", (600, 80)),
        ("w=99999&h=99999", (2000, 400)),
        ("w=-1&h=tall", (1, 80)),
    ],
)
async def test_waveform_is_a_png_of_a_bounded_size(query: str, size: tuple[int, int]) -> None:
    source = recording([audio_record(1, "tts_frame", "a")], {"a": b"\x11\x22" * 160})
    async with debugger_client(source) as client:
        response = await client.get(f"/api/audio/waveform/t1?{query}")
        body = await response.read()
    assert response.status == 200
    assert response.content_type == "image/png"
    assert response.headers["Cache-Control"] == "no-store"
    assert body[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", body[16:24]) == size


@pytest.mark.parametrize("route", ["concat", "waveform"])
async def test_a_request_that_makes_no_sense_is_refused(route: str) -> None:
    source = recording([audio_record(1, "tts_frame", "a")], {"a": b"\x11\x22"})
    async with debugger_client(source) as client:
        for path, status in (
            ("no-such-turn", 404),
            ("t1?track=mic", 404),
            ("t1?track=bogus", 400),
            ("x" * 200, 400),
        ):
            response = await client.get(f"/api/audio/{route}/{path}")
            assert response.status == status, path


@pytest.mark.parametrize("route", ["concat", "waveform"])
async def test_audio_that_cannot_be_played_says_why(route: str) -> None:
    source = recording(
        [
            audio_record(1, "stage_start", "phone", stage="stt", sample_width=1),
            audio_record(2, "tts_frame", "a"),
            audio_record(3, "tts_frame", "b", sample_rate=24_000),
        ],
        {"phone": b"\x55" * 160, "a": b"\x11\x22", "b": b"\x11\x22"},
    )
    async with debugger_client(source) as client:
        for track, status, code in (
            ("mic", 415, "UNSUPPORTED_AUDIO"),
            ("tts", 409, "MIXED_AUDIO_FORMATS"),
        ):
            response = await client.get(f"/api/audio/{route}/t1?track={track}")
            assert response.status == status
            assert (await response.json())["error_code"] == code


async def test_a_waveform_of_too_much_audio_is_refused() -> None:
    source = recording(
        [audio_record(1, "tts_frame", "long")], {"long": bytes(MAX_ANALYZED_BYTES + 2)}
    )
    async with debugger_client(source) as client:
        response = await client.get("/api/audio/waveform/t1")
        assert response.status == 413
        assert await response.json() == {
            "error_code": "AUDIO_TOO_LARGE",
            "message": "The tts audio of this turn is over 32 MB, which is too much to check here",
        }
