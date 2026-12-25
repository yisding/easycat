"""The echo checks of a turn: what the numbers say, and ``/api/aec``."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.audio.noise_reduction import PassthroughNoiseReducer
from easycat.debugger._aec import (
    aec_diagnostics,
    double_talk,
    echo_reduction,
    loudness,
    self_echo,
)
from easycat.debugger._audio import MAX_ANALYZED_BYTES, AudioError, TurnAudio
from easycat.debugger._sources import _bundle_source, _run_bundle_source
from easycat.journal import InMemoryRingBuffer
from easycat.journal.artifacts import InMemoryArtifactStore
from easycat.journal.records import AEC_REFERENCE_FRAME_NAME
from easycat.session._session import Session
from easycat.session._types import SessionParts
from easycat.session.turn_manager import TurnTakingConfig

from ._server_helpers import (
    _build_voice_bundle,
    _DistinctiveTTS,
    _FakeAgent,
    _FakeSTT,
    _FakeTransport,
    _FakeVAD,
    _silent_chunk,
    answered_turn,
    audio_record,
    debugger_client,
    flat_journal_bundle,
    recording,
    run_one_turn_then_stop,
)

WINDOW = 320  # samples in 20 ms at 16 kHz
SECOND_NS = 1_000_000_000


def _windows(*levels: int, samples: int = WINDOW) -> bytes:
    """Return PCM16 with one 20 ms window at each level."""
    return b"".join(np.full(samples, level, "<i2").tobytes() for level in levels)


# What the numbers say.


def test_loudness_has_one_value_for_each_20_ms() -> None:
    audio = TurnAudio([_windows(4000, 100), _windows(-50)], PCM16_MONO_16K, start_ns=0)
    assert loudness(audio).tolist() == [4000, 100, 50]
    # The last window can be shorter.
    short = TurnAudio([_windows(4000), _windows(20, samples=7)], PCM16_MONO_16K, start_ns=0)
    assert loudness(short).tolist() == [4000, 20]
    # The window follows the sample rate and the channels.
    stereo = AudioFormat(8_000, 2, 2)
    assert loudness(TurnAudio([_windows(4000, 100)], stereo, None)).tolist() == [4000, 100]
    assert loudness(None).tolist() == []


@pytest.mark.parametrize(
    ("raw_mic", "post_aec", "decibels"),
    [
        (8000, 80, 40.0),
        (6000, 6000, 0.0),  # the echo canceller removed nothing
        (0, 0, None),  # there was nothing to remove
    ],
)
def test_echo_reduction(raw_mic: float, post_aec: float, decibels: float | None) -> None:
    assert echo_reduction(np.array([raw_mic]), np.array([post_aec])) == [
        decibels if decibels is None else pytest.approx(decibels)
    ]


def test_echo_reduction_is_finite_when_nothing_is_left() -> None:
    [decibels] = echo_reduction(np.array([8000.0]), np.array([0.0]))
    assert decibels is not None
    assert 100 < decibels < 1_000


def test_double_talk_is_where_both_are_loud() -> None:
    reference = np.array([500.0, 500.0, 0.0, 500.0, 500.0])
    raw_mic = np.array([500.0, 500.0, 500.0, 0.0, 500.0, 500.0])
    assert double_talk(reference, raw_mic) == [{"start": 0, "end": 2}, {"start": 4, "end": 5}]
    assert double_talk(np.array([500.0, 0.0]), np.array([0.0, 500.0])) == []


def test_self_echo_is_loud_audio_that_is_not_an_interruption() -> None:
    post_aec = np.array([0.0] * 10 + [8000.0] + [0.0] * 10)
    assert self_echo(post_aec, []) == [{"frame": 10, "rms": 8000}]
    assert self_echo(post_aec, [5]) == []
    assert self_echo(post_aec, [4]) == [{"frame": 10, "rms": 8000}]


# The checks of one recorded turn.


def _turn(**tracks: bytes) -> list[dict[str, Any]]:
    names = {
        "raw_mic": "stage_start",
        "reference": AEC_REFERENCE_FRAME_NAME,
        "post_aec": "stage_complete",
    }
    return [
        {
            **audio_record(sequence, names[track], track, stage="audio"),
            "timing": {"mono_ns": SECOND_NS},
        }
        for sequence, track in enumerate(tracks, start=1)
    ]


def test_diagnostics_of_a_turn_compare_its_three_tracks() -> None:
    tracks = {
        "raw_mic": _windows(8000, 0, 8000, 4000),
        "reference": _windows(4000, 4000, 0, 4000),
        "post_aec": _windows(80, 0, 8000, 4000),
    }
    result = aec_diagnostics(recording(_turn(**tracks), tracks), "t1")
    assert result == {
        "turn_id": "t1",
        "has_reference": True,
        "tracks": {
            "raw_mic": {"frame_count": 1},
            "reference": {"frame_count": 1},
            "post_aec": {"frame_count": 1},
        },
        "frame_ms": 20,
        "erle": {
            "frames": [pytest.approx(40), None, pytest.approx(0), pytest.approx(0)],
            "mean_db": pytest.approx(40 / 3),
        },
        "double_talk": [{"start": 0, "end": 1}, {"start": 3, "end": 4}],
        "self_echo": [{"frame": 2, "rms": 8000}, {"frame": 3, "rms": 4000}],
        "interruption_frames": [],
    }


def test_each_track_is_read_in_its_own_sample_rate() -> None:
    """Speech for the bot often has another rate than the microphone."""
    tracks = {
        "raw_mic": _windows(0, 8000),
        "reference": _windows(0, 8000, samples=480),
        "post_aec": _windows(0, 0),
    }
    records = _turn(**tracks)
    records[1]["data"]["sample_rate"] = 24_000
    result = aec_diagnostics(recording(records, tracks), "t1")
    assert result["double_talk"] == [{"start": 1, "end": 2}]


@pytest.mark.parametrize(
    ("interruption", "frames"),
    [
        ({"name": "assistant_interruption_notified"}, [15]),
        ({"name": "turn_state_changed", "data": {"to": "user_speaking"}}, [15]),
        ({"name": "turn_state_changed", "data": {"to": "bot_speaking"}}, []),
        ({"name": "turn_state_changed", "data": None}, []),
        ({"name": "assistant_interruption_notified", "turn_id": "t2"}, []),
    ],
)
@pytest.mark.parametrize("nested", [True, False], ids=["bundle", "sqlite"])
def test_an_interruption_explains_loud_audio(
    interruption: dict[str, Any], frames: list[int], nested: bool
) -> None:
    """The time is in ``timing`` in a bundle, and beside the other fields in a crash journal."""
    at_ns = SECOND_NS + 15 * 20_000_000
    time = {"timing": {"mono_ns": at_ns}} if nested else {"mono_ns": at_ns}
    tracks = {"post_aec": _windows(*[0] * 4, 8000, *[0] * 10, 8000, *[0] * 4)}
    records = [*_turn(**tracks), {"sequence": 9, "turn_id": "t1", **time, **interruption}]

    result = aec_diagnostics(recording(records, tracks), "t1")

    assert result["interruption_frames"] == frames
    assert [hit["frame"] for hit in result["self_echo"]] == ([4] if frames else [4, 15])


def test_a_crash_journal_has_the_same_checks(tmp_path) -> None:
    bundle = flat_journal_bundle(
        tmp_path,
        [
            (1, "stage_complete", SECOND_NS, {"stage": "audio"}, "post"),
            (2, "assistant_interruption_notified", SECOND_NS + 1_000_000, {}, None),
        ],
        {"post": _windows(8000)},
    )
    result = aec_diagnostics(_run_bundle_source(bundle, label="j.sqlite"), "t1")
    assert result["interruption_frames"] == [0]
    assert result["self_echo"] == []


def test_phone_audio_has_no_checks_instead_of_wrong_ones() -> None:
    tracks = {"raw_mic": bytes(range(64)), "post_aec": bytes(range(64))}
    records = _turn(**tracks)
    for record in records:
        record["data"]["sample_width"] = 1
    result = aec_diagnostics(recording(records, tracks), "t1")
    assert result["unsupported"] is True
    assert "erle" not in result


def test_too_much_audio_is_an_error() -> None:
    tracks = {"reference": bytes(MAX_ANALYZED_BYTES + 2)}
    with pytest.raises(AudioError, match="over 32 MB"):
        aec_diagnostics(recording(_turn(**tracks), tracks), "t1")


# A session with an echo canceller, over HTTP.


class _PassthroughAEC:
    """Echo canceller that returns the mic chunk and accepts every reference."""

    async def process(self, chunk):
        return chunk

    def feed_reference(self, chunk) -> None: ...
    def configure(self, **_kw) -> None: ...


class _DeliveringTransport(_FakeTransport):
    """Say that the audio was delivered. Only delivered audio is a reference."""

    async def send_audio(self, chunk) -> bool:
        await super().send_audio(chunk)
        return True


async def _aec_bundle(tmp_path):
    artifact_store = InMemoryArtifactStore()
    journal = InMemoryRingBuffer(capacity=2048, artifact_store=artifact_store)
    session = Session(
        SessionParts(
            transport=_DeliveringTransport([_silent_chunk(), _silent_chunk()]),
            vad=_FakeVAD(),
            stt=_FakeSTT(),
            agent=_FakeAgent(),
            tts=_DistinctiveTTS(),
            noise_reducer=PassthroughNoiseReducer(),
            echo_canceller=_PassthroughAEC(),
            enable_noise_reduction=False,
            capture_aec_reference=True,
            turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
            journal=journal,
            artifact_store=artifact_store,
        )
    )
    await run_one_turn_then_stop(session)
    path = tmp_path / "aec.zip"
    session.export_debug_bundle(str(path))
    return path


async def test_a_recorded_session_has_checks_and_a_picture_of_each_track(tmp_path) -> None:
    pytest.importorskip("aiohttp")
    source = _bundle_source(await _aec_bundle(tmp_path))
    turn = answered_turn(source)
    async with debugger_client(source) as client:
        result = await (await client.get(f"/api/aec/{turn}")).json()
        assert result["has_reference"] is True
        for track, audio in result["tracks"].items():
            assert audio["frame_count"] > 0, track
            picture = await client.get(f"/api/audio/waveform/{turn}?track={track}")
            assert picture.status == 200, track


async def test_a_session_without_an_echo_canceller_has_no_reference(tmp_path) -> None:
    pytest.importorskip("aiohttp")
    source = _bundle_source(await _build_voice_bundle(tmp_path))
    async with debugger_client(source) as client:
        result = await (await client.get(f"/api/aec/{answered_turn(source)}")).json()
        assert result["has_reference"] is False
        assert result["tracks"]["reference"] == {"frame_count": 0}
        assert result["double_talk"] == result["self_echo"] == []


async def test_a_turn_with_too_much_audio_is_refused() -> None:
    pytest.importorskip("aiohttp")
    tracks = {"reference": bytes(MAX_ANALYZED_BYTES + 2)}
    async with debugger_client(recording(_turn(**tracks), tracks)) as client:
        response = await client.get("/api/aec/t1")
        assert response.status == 413
        assert (await response.json())["error_code"] == "AUDIO_TOO_LARGE"
