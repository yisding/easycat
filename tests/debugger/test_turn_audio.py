"""Collecting the recorded audio of a turn. A recording can hold anything, so it is not trusted."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.debugger._audio import AudioError, recorded_format, turn_audio
from easycat.journal.records import AEC_REFERENCE_FRAME_NAME

from ._server_helpers import audio_record, recording


@pytest.mark.parametrize(
    ("track", "name", "stage"),
    [
        ("tts", "tts_frame", "tts"),
        ("mic", "stage_start", "stt"),
        ("vad", "stage_start", "vad"),
        ("raw_mic", "stage_start", "audio"),
        ("reference", AEC_REFERENCE_FRAME_NAME, "audio"),
        ("post_aec", "stage_complete", "audio"),
    ],
)
def test_a_track_has_its_own_frames_in_recorded_order(track: str, name: str, stage: str) -> None:
    everything = [
        audio_record(1, "tts_frame", "tts", stage="tts"),
        audio_record(2, "stage_start", "stt", stage="stt"),
        audio_record(3, "stage_start", "vad", stage="vad"),
        audio_record(4, "stage_start", "raw", stage="audio"),
        audio_record(5, AEC_REFERENCE_FRAME_NAME, "ref", stage="audio"),
        audio_record(6, "stage_complete", "post", stage="audio"),
        {**audio_record(7, name, "other turn", stage=stage), "turn_id": "t2"},
    ]
    others = [r for r in everything if (r["name"], r["data"]["stage"]) != (name, stage)]
    wanted = [
        audio_record(9, name, "second", stage=stage),
        audio_record(8, name, "first", stage=stage),
    ]
    artifacts = {
        **{ref: b"XX" for ref in ("tts", "stt", "vad", "raw", "ref", "post", "other turn")},
        "first": b"11",
        "second": b"22",
    }

    audio = turn_audio(recording([*others, *wanted], artifacts), "t1", track)

    assert audio is not None
    assert audio.frames == [b"11", b"22"]
    assert audio.pcm == b"1122"
    assert audio.format == PCM16_MONO_16K


def test_a_turn_without_the_track_has_no_audio() -> None:
    source = recording([audio_record(1, "tts_frame", "missing")], {})
    assert turn_audio(source, "t1", "tts") is None
    assert turn_audio(source, "nope", "tts") is None


@pytest.mark.parametrize("sequence", ["bad", True, None])
def test_a_record_without_a_sequence_number_is_skipped(sequence: Any) -> None:
    source = recording(
        [audio_record(sequence, "tts_frame", "bad"), audio_record(2, "tts_frame", "ok")],
        {"bad": b"NO", "ok": b"OK"},
    )
    audio = turn_audio(source, "t1", "tts")
    assert audio is not None
    assert audio.frames == [b"OK"]


def test_a_microphone_frame_of_another_format_is_left_out_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = recording(
        [
            audio_record(1, "stage_start", "a", stage="stt"),
            audio_record(2, "stage_start", "b", stage="stt", sample_rate=8_000),
        ],
        {"a": b"\x01\x00", "b": b"\x02\x00"},
    )
    with caplog.at_level(logging.WARNING):
        audio = turn_audio(source, "t1", "mic")
    assert audio is not None
    assert audio.frames == [b"\x01\x00"]
    assert "Left out 1 frames of the mic audio in turn t1" in caplog.text


def test_speech_of_the_bot_in_two_formats_is_an_error() -> None:
    source = recording(
        [
            audio_record(1, "tts_frame", "a"),
            audio_record(2, "tts_frame", "b", sample_rate=24_000),
        ],
        {"a": b"\x01\x00", "b": b"\x02\x00"},
    )
    with pytest.raises(AudioError, match="more than one audio format") as error:
        turn_audio(source, "t1", "tts")
    assert (error.value.code, error.value.status) == ("MIXED_AUDIO_FORMATS", 409)


def test_more_audio_than_the_limit_is_an_error() -> None:
    source = recording(
        [audio_record(1, "tts_frame", "a"), audio_record(2, "tts_frame", "b")],
        {"a": b"\x01\x00", "b": b"\x02\x00"},
    )
    assert turn_audio(source, "t1", "tts", max_bytes=4) is not None
    assert turn_audio(source, "t1", "tts", max_bytes=None) is not None
    with pytest.raises(AudioError) as error:
        turn_audio(source, "t1", "tts", max_bytes=3)
    assert (error.value.code, error.value.status) == ("AUDIO_TOO_LARGE", 413)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"sample_rate": float("inf"), "channels": "2", "sample_width": None},
        {"sample_rate": 1, "channels": 0, "sample_width": 0},
        {"sample_rate": 10_000_000, "channels": 64, "sample_width": -2, "encoding": 7},
        {"sample_rate": True, "channels": True},
    ],
)
def test_a_format_that_makes_no_sense_reads_as_16_khz_mono(data: dict[str, Any]) -> None:
    assert recorded_format(data) == PCM16_MONO_16K


def test_a_sample_width_that_the_debugger_cannot_read_stays_as_recorded() -> None:
    """The page then says so, instead of playing noise."""
    recorded = {"sample_rate": 8_000, "channels": 1, "sample_width": 1, "encoding": "mulaw"}
    assert recorded_format(recorded) == AudioFormat(8_000, 1, 1, "mulaw")
