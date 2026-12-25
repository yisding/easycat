"""``PCM16StreamResampler``, which resamples live audio chunk by chunk."""

from __future__ import annotations

import math
import struct

import pytest

from easycat.audio.convert import PCM16StreamResampler
from tests.audio._signals import alias_attenuation_db, tone_10khz


def test_downsampling_suppresses_aliases() -> None:
    stream = PCM16StreamResampler(16_000)
    tone = tone_10khz(48_000)

    output = b"".join(
        stream.process(tone[offset : offset + 1_920], 48_000)
        for offset in range(0, len(tone), 1_920)
    )

    assert alias_attenuation_db(output + stream.finish(), 16_000) < -60


@pytest.mark.parametrize(
    ("from_rate", "to_rate", "frame_samples", "max_frames"),
    [
        (48_000, 16_000, 960, 2),
        (8_000, 16_000, 160, 1),
    ],
)
def test_the_first_frames_of_a_call_come_out_soon(
    from_rate: int,
    to_rate: int,
    frame_samples: int,
    max_frames: int,
) -> None:
    stream = PCM16StreamResampler(to_rate)
    frame = bytes(frame_samples * 2)

    outputs = [stream.process(frame, from_rate) for _ in range(max_frames)]

    assert any(outputs)


@pytest.mark.parametrize(("from_rate", "to_rate"), [(24_000, 16_000), (48_000, 16_000)])
def test_stream_resampler_matches_whole_signal_across_chunk_boundaries(
    from_rate: int,
    to_rate: int,
) -> None:
    samples = [
        int(14_000 * math.sin(2 * math.pi * 1_100 * index / from_rate))
        for index in range(from_rate // 5)
    ]
    payload = struct.pack(f"<{len(samples)}h", *samples)
    whole = PCM16StreamResampler(to_rate)
    expected = whole.process(payload, from_rate) + whole.finish()
    stream = PCM16StreamResampler(to_rate)
    parts: list[bytes] = []
    cursor = 0
    for chunk_samples in (137, 509, 43, 997, 251):
        if cursor >= len(payload):
            break
        end = min(len(payload), cursor + chunk_samples * 2)
        parts.append(stream.process(payload[cursor:end], from_rate))
        cursor = end
    if cursor < len(payload):
        parts.append(stream.process(payload[cursor:], from_rate))
    parts.append(stream.finish())

    actual = b"".join(parts)
    assert len(actual) == len(expected)
    actual_samples = struct.unpack(f"<{len(actual) // 2}h", actual)
    expected_samples = struct.unpack(f"<{len(expected) // 2}h", expected)
    assert (
        max(
            abs(left - right) for left, right in zip(actual_samples, expected_samples, strict=True)
        )
        <= 1
    )


def test_stream_resampler_carries_split_sample_byte() -> None:
    stream = PCM16StreamResampler(16_000)

    first = stream.process(b"\x01\x02\x03", 16_000)
    second = stream.process(b"\x04", 16_000)

    assert first == b"\x01\x02"
    assert second == b"\x03\x04"
    assert stream.finish() == b""


def test_stream_resampler_reports_output_retained_until_finish() -> None:
    data = struct.pack("<1600h", *range(1600))
    stream = PCM16StreamResampler(24_000)

    emitted = stream.process(data, 16_000)
    pending = stream.pending_output_bytes

    assert pending == 1600 * 3 // 2 * 2 - len(emitted)
    assert len(stream.finish()) == pending
    assert stream.pending_output_bytes == 0


@pytest.mark.parametrize(("from_rate", "to_rate"), [(48_000, 16_000), (16_000, 24_000)])
@pytest.mark.parametrize("sample_count", range(1, 12))
def test_soxr_stream_pending_bytes_match_finish(
    from_rate: int,
    to_rate: int,
    sample_count: int,
) -> None:
    stream = PCM16StreamResampler(to_rate)
    data = struct.pack(f"<{sample_count}h", *range(sample_count))

    stream.process(data, from_rate)
    pending = stream.pending_output_bytes
    tail = stream.finish()

    assert len(tail) == pending


def test_stream_resampler_finishes_before_source_rate_change() -> None:
    stream = PCM16StreamResampler(16_000)
    first_source = struct.pack("<5h", 0, 1000, 2000, 3000, 4000)
    second_source = struct.pack("<4h", 5000, 6000, 7000, 8000)

    output = stream.process(first_source, 8_000)
    output += stream.process(second_source, 24_000)
    output += stream.finish()

    first_segment = PCM16StreamResampler(16_000)
    expected = first_segment.process(first_source, 8_000) + first_segment.finish()
    second_segment = PCM16StreamResampler(16_000)
    expected += second_segment.process(second_source, 24_000) + second_segment.finish()
    assert output == expected


# ── No delay ─────────────────────────────────────────────────────────
#
# A filter that does not make up for its own delay fades each segment in from zero, and
# loses the last source samples in ``finish()``.

_FROM_RATE = 48_000
_TO_RATE = 16_000
_FRAME_SAMPLES = 960  # 20 ms at 48 kHz
_LEVEL = 10_000


def _stream(samples: list[int]) -> list[int]:
    data = struct.pack(f"<{len(samples)}h", *samples)
    stream = PCM16StreamResampler(_TO_RATE)
    frame_bytes = _FRAME_SAMPLES * 2
    output = b"".join(
        stream.process(data[offset : offset + frame_bytes], _FROM_RATE)
        for offset in range(0, len(data), frame_bytes)
    )
    output += stream.finish()
    return list(struct.unpack(f"<{len(output) // 2}h", output))


def test_stream_downsample_keeps_final_source_samples() -> None:
    """A 30-sample burst ending the stream must survive ``finish()``."""
    samples = [0] * (2 * _FRAME_SAMPLES) + [_LEVEL] * 30

    out = _stream(samples)

    assert len(out) == len(samples) * _TO_RATE // _FROM_RATE
    tail = out[-5:]
    # Without delay compensation the tail is ~0: the burst never comes out.
    assert sum(tail) / len(tail) > 0.8 * _LEVEL, tail


def test_stream_downsample_does_not_fade_in_from_zero() -> None:
    """A constant signal must reach its level within the first output samples."""
    out = _stream([_LEVEL] * (2 * _FRAME_SAMPLES))

    # With zero filter history the first ~10 output samples are ~0.
    assert min(out[2:]) > 0.8 * _LEVEL, out[:12]


def test_stream_downsample_impulse_is_not_delayed() -> None:
    """An impulse at source sample 960 must peak at output sample 320 (960 / 3)."""
    samples = [0] * (3 * _FRAME_SAMPLES)
    samples[_FRAME_SAMPLES] = 30_000

    out = _stream(samples)

    peak = max(range(len(out)), key=lambda index: out[index])
    assert peak == _FRAME_SAMPLES // 3, peak
