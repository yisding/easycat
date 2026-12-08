"""Linear streaming downsampling must not delay audio past ``finish()``.

``_StreamingLinearState`` runs its 63-tap anti-alias FIR causally (zero
history at stream start) and never compensates the 31-sample group delay.
``PCM16StreamResampler.finish()`` then stops at the nominal output count, so:

* each segment fades in from zero instead of starting at the signal level, and
* the last ~31 source samples of every segment never reach the output.

The batch linear path (``_resample_linear``) and the SoXR stream are delay
compensated and keep both ends. These tests pin the expected behaviour; the
linear-backend cases are strict xfails until the streaming fallback is fixed.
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

_LINEAR_XFAIL = pytest.mark.xfail(
    strict=True,
    reason="streaming linear FIR group delay is not compensated (gh 1391)",
)
_BACKENDS = [
    pytest.param("soxr", id="soxr"),
    pytest.param("linear", id="linear", marks=_LINEAR_XFAIL),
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
    # Linear today: the tail is ~0 (mean about -120); the burst never comes out.
    assert sum(tail) / len(tail) > 0.8 * _LEVEL, tail


@pytest.mark.parametrize("backend", _BACKENDS)
def test_stream_downsample_does_not_fade_in_from_zero(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """A constant signal must reach its level within the first output samples."""
    out = _stream(monkeypatch, backend, [_LEVEL] * (2 * _FRAME_SAMPLES))

    # Linear today: the first ~10 output samples are ~0 (FIR zero history).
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
    # Linear today: the peak lands at 330, i.e. 31 source samples (~0.65 ms) late.
    assert peak == _FRAME_SAMPLES // 3, peak
