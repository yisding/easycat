"""The rules and the frame loop that every VAD backend shares."""

from __future__ import annotations

import asyncio
import math
import struct
from fractions import Fraction
from typing import Literal

import pytest

from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import VADStartSpeaking, VADStopSpeaking
from tests.vad._helpers import LoudnessVAD, events_of, make_chunk, silence

_LEAD_OFFSETS = range(0, 400, 7)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"min_speech_duration_ms": -1}, "min_speech_duration_ms must be a non-negative number"),
        ({"min_silence_duration_ms": -1}, "min_silence_duration_ms must be a non-negative number"),
        ({"min_speech_duration_ms": float("nan")}, "min_speech_duration_ms"),
        ({"min_silence_duration_ms": float("inf")}, "min_silence_duration_ms"),
        ({"sensitivity": -0.1}, "sensitivity must be between 0 and 1"),
        ({"sensitivity": 1.1}, "sensitivity must be between 0 and 1"),
        ({"sensitivity": float("nan")}, "sensitivity must be a number between 0 and 1"),
    ],
)
def test_configure_rejects_impossible_values(kwargs: dict[str, float], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        LoudnessVAD().configure(**kwargs)


# ── Start and stop rules ─────────────────────────────────────────────


def _frames_to_fire(
    *,
    frame_samples: int,
    sample_rate: int,
    min_ms: float,
    lead_frames: int,
    gate: Literal["start", "stop"],
) -> int:
    """Return how many frames it takes until the event of *gate* comes.

    ``lead_frames`` frames of the opposite come first, so that the count starts at another
    position in the stream.
    """
    vad = LoudnessVAD()
    vad.configure(min_speech_duration_ms=min_ms, min_silence_duration_ms=min_ms)
    if gate == "stop":
        vad._is_speaking = True
        vad._speech_confirmed = True
    lead_prob, gate_prob = (0.0, 1.0) if gate == "start" else (1.0, 0.0)
    expected = VADStartSpeaking if gate == "start" else VADStopSpeaking

    for _ in range(lead_frames):
        now = vad._advance_audio_time(frame_samples, sample_rate)
        assert list(vad._evaluate_speech(lead_prob, now)) == []

    for frames in range(1, 10_000):
        now = vad._advance_audio_time(frame_samples, sample_rate)
        events = list(vad._evaluate_speech(gate_prob, now))
        if events:
            assert [type(event) for event in events] == [expected]
            return frames
    raise AssertionError("gate never fired")


@pytest.mark.parametrize("gate", ["start", "stop"])
@pytest.mark.parametrize(
    ("frame_samples", "sample_rate", "min_ms"),
    [
        (800, 16_000, 250),  # FunASR, 50 ms
        (512, 16_000, 256),  # Silero, 32 ms
        (512, 16_000, 64),
        (256, 16_000, 160),  # TEN, 16 ms
        (512, 16_000, 0),  # the first frame is enough
        (800, 16_000, 260),  # not a whole number of frames
        (800, 16_000, 249.5),
        (800, 16_000, 250.5),
        # Frames that are not a whole number of microseconds, where a rounded sum drifts.
        (125, 16_000, 250),
        (160, 48_000, 160),
        (441, 48_000, 1222),
        (512, 44_100, 1161),
        (160, 44_100, 439),
    ],
)
def test_the_wait_does_not_depend_on_the_position_in_the_stream(
    frame_samples: int, sample_rate: int, min_ms: float, gate: Literal["start", "stop"]
) -> None:
    counts = {
        _frames_to_fire(
            frame_samples=frame_samples,
            sample_rate=sample_rate,
            min_ms=min_ms,
            lead_frames=lead,
            gate=gate,
        )
        for lead in _LEAD_OFFSETS
    }

    # The wait starts at the end of the first frame.
    frames_after_first = math.ceil(Fraction(min_ms) * sample_rate / (1000 * frame_samples))
    assert counts == {frames_after_first + 1}


async def test_a_burst_of_audio_is_measured_in_audio_and_not_in_clock_time() -> None:
    vad = LoudnessVAD()
    vad.configure(min_speech_duration_ms=250, min_silence_duration_ms=150)

    events = await events_of(vad, make_chunk(1000, n_samples=16_000), make_chunk(0, 16_000))

    assert events == [VADStartSpeaking, VADStopSpeaking]
    assert vad._audio_time == Fraction(125 * 256, 16_000)


# ── Frame loop ───────────────────────────────────────────────────────


async def test_a_stereo_frame_that_was_cut_in_two_is_joined_before_the_downmix() -> None:
    vad = LoudnessVAD()
    fmt = AudioFormat(sample_rate=16_000, channels=2, sample_width=2)
    data = struct.pack("<6h", 100, 300, 1_000, 2_000, 3_000, 4_000)

    await events_of(vad, AudioChunk(data[:6], fmt), AudioChunk(data[6:], fmt))

    assert vad._buffer == struct.pack("<3h", 200, 1_500, 3_500)


async def test_a_long_chunk_lets_other_tasks_run_between_its_frames() -> None:
    """Otherwise a cancelled turn waits for all the audio that came in before it."""
    vad = LoudnessVAD()
    frames_before_the_task: list[int] = []

    async def note() -> None:
        frames_before_the_task.append(len(vad.frames))

    task = asyncio.create_task(note())
    await events_of(vad, make_chunk(n_samples=256 * 3))
    await task

    assert frames_before_the_task == [1]
    assert len(vad.frames) == 3


@pytest.mark.parametrize(
    ("first_rate", "second_rate"),
    [(48_000, 16_000), (24_000, 16_000), (8_000, 16_000), (48_000, 24_000), (16_000, 48_000)],
)
async def test_no_audio_is_lost_when_the_source_rate_changes(
    first_rate: int, second_rate: int
) -> None:
    vad = LoudnessVAD()

    await events_of(
        vad,
        *(silence(15, first_rate) for _ in range(2)),
        *(silence(15, second_rate) for _ in range(10)),
    )

    waiting = (len(vad._buffer) + vad._audio_resampler.pending_output_bytes) // 2
    fed = 12 * 240
    assert abs(len(vad.frames) * 256 + waiting - fed) <= 1
    assert vad._audio_time == Fraction(len(vad.frames) * 256, 16_000)


# ── Lifecycle ────────────────────────────────────────────────────────


async def test_reset_forgets_the_audio_and_the_speech() -> None:
    vad = LoudnessVAD()
    vad.configure(min_speech_duration_ms=0)
    assert await events_of(vad, make_chunk(1000, n_samples=300)) == [VADStartSpeaking]

    vad.reset()

    assert vad._buffer == b""
    assert vad._audio_time == 0
    assert await events_of(vad, make_chunk(1000, n_samples=300)) == [VADStartSpeaking]


async def test_a_closed_vad_loads_its_model_again() -> None:
    vad = LoudnessVAD()
    vad.close()
    assert vad._model is None

    await events_of(vad, make_chunk())

    assert vad._model is not None
