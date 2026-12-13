"""Linear streaming downsampling must not delay audio past ``finish()``.

``_StreamingLinearState`` runs a 63-tap anti-alias FIR. Without compensating
its 31-sample group delay (gh 1391), each segment faded in from zero and the
last ~31 source samples never reached the output once
``PCM16StreamResampler.finish()`` stopped at the nominal output count.

The batch linear path (``_resample_linear``) and the SoXR stream are delay
compensated and keep both ends; these tests pin the same behaviour for the
streaming linear fallback.
"""

from __future__ import annotations

import struct

import pytest

import easycat._audio_utils as au
from easycat._audio_utils import PCM16StreamResampler

_FROM_RATE = 48_000
_TO_RATE = 16_000
_FRAME_SAMPLES = 960  # 20 ms at 48 kHz
_LEVEL = 10_000

_BACKENDS = [
    pytest.param("soxr", id="soxr"),
    pytest.param("linear", id="linear"),
]


def _stream(monkeypatch: pytest.MonkeyPatch, backend: str, samples: list[int]) -> list[int]:
    if backend == "soxr":
        pytest.importorskip("soxr")
    monkeypatch.setattr(au, "_resolved_backend", backend)
    data = struct.pack(f"<{len(samples)}h", *samples)
    stream = PCM16StreamResampler(_TO_RATE)
    frame_bytes = _FRAME_SAMPLES * 2
    output = b"".join(
        stream.process(data[offset : offset + frame_bytes], _FROM_RATE)
        for offset in range(0, len(data), frame_bytes)
    )
    output += stream.finish()
    return list(struct.unpack(f"<{len(output) // 2}h", output))


@pytest.mark.parametrize("backend", _BACKENDS)
def test_stream_downsample_keeps_final_source_samples(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """A 30-sample burst ending the stream must survive ``finish()``."""
    samples = [0] * (2 * _FRAME_SAMPLES) + [_LEVEL] * 30

    out = _stream(monkeypatch, backend, samples)

    assert len(out) == len(samples) * _TO_RATE // _FROM_RATE
    tail = out[-5:]
    # Without delay compensation the tail was ~0: the burst never came out.
    assert sum(tail) / len(tail) > 0.8 * _LEVEL, tail


@pytest.mark.parametrize("backend", _BACKENDS)
def test_stream_downsample_does_not_fade_in_from_zero(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """A constant signal must reach its level within the first output samples."""
    out = _stream(monkeypatch, backend, [_LEVEL] * (2 * _FRAME_SAMPLES))

    # With zero FIR history the first ~10 output samples were ~0.
    assert min(out[2:]) > 0.8 * _LEVEL, out[:12]


def test_batch_linear_downsample_keeps_both_ends() -> None:
    """Control: the one-shot linear resampler already preserves both ends."""
    samples = [0] * (2 * _FRAME_SAMPLES) + [_LEVEL] * 30
    data = struct.pack(f"<{len(samples)}h", *samples)
    out = au._resample_linear(data, _FROM_RATE, _TO_RATE)
    tail = struct.unpack(f"<{len(out) // 2}h", out)[-5:]
    assert sum(tail) / len(tail) > 0.8 * _LEVEL

    dc = struct.pack(f"<{_FRAME_SAMPLES}h", *([_LEVEL] * _FRAME_SAMPLES))
    dc_out = struct.unpack(f"<{_FRAME_SAMPLES // 3}h", au._resample_linear(dc, 48_000, 16_000))
    assert min(dc_out) > 0.8 * _LEVEL


def test_stream_linear_upsample_is_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: upsampling has no FIR, so the linear stream keeps both ends."""
    monkeypatch.setattr(au, "_resolved_backend", "linear")
    samples = [0] * 160 + [_LEVEL] * 10
    data = struct.pack(f"<{len(samples)}h", *samples)
    stream = PCM16StreamResampler(48_000)
    out = stream.process(data, 16_000) + stream.finish()
    tail = struct.unpack(f"<{len(out) // 2}h", out)[-5:]
    assert min(tail) == _LEVEL


@pytest.mark.parametrize("backend", _BACKENDS)
def test_stream_downsample_impulse_is_not_delayed(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """An impulse at source sample 960 must peak at output sample 320 (960 / 3)."""
    samples = [0] * (3 * _FRAME_SAMPLES)
    samples[_FRAME_SAMPLES] = 30_000

    out = _stream(monkeypatch, backend, samples)

    peak = max(range(len(out)), key=lambda index: out[index])
    # Uncompensated, the peak landed at 330: 31 source samples (~0.65 ms) late.
    assert peak == _FRAME_SAMPLES // 3, peak
