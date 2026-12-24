"""Streaming downsampling must not delay audio past ``finish()``.

A filter that does not compensate its group delay (gh 1391) fades each segment
in from zero and loses the last source samples once
``PCM16StreamResampler.finish()`` stops at the nominal output count.
"""

from __future__ import annotations

import struct

from easycat.audio.convert import PCM16StreamResampler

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
