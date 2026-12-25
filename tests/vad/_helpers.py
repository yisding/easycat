from __future__ import annotations

import struct
from collections.abc import Iterator
from fractions import Fraction

import numpy as np

from easycat.audio.format import PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.events import Event
from easycat.vad.base import _VADBase


def make_chunk(value: int = 0, n_samples: int = 512) -> AudioChunk:
    """Create a PCM16 chunk filled with the given sample value."""
    data = struct.pack(f"<{n_samples}h", *([value] * n_samples))
    return AudioChunk(data=data, format=PCM16_MONO_16K)


def silence(ms: int, sample_rate: int) -> AudioChunk:
    fmt = AudioFormat(sample_rate=sample_rate, channels=1, sample_width=2)
    return AudioChunk(data=bytes(sample_rate * ms // 1000 * 2), format=fmt)


async def events_of(vad: _VADBase, *chunks: AudioChunk) -> list[type[Event]]:
    """Return the types of the events that *chunks* lead to."""
    return [type(event) for chunk in chunks async for event in vad.process(chunk)]


class LoudnessVAD(_VADBase):
    """A VAD that takes every frame with a sound in it for speech, and keeps the frames."""

    _frame_samples = 256

    def __init__(self) -> None:
        super().__init__()
        self.frames: list[np.ndarray] = []
        self._load_model()

    def _load_model(self) -> None:
        self._model = object()

    def _detect(self, frame: np.ndarray, audio_time: Fraction) -> Iterator[Event]:
        self.frames.append(frame)
        return self._evaluate_speech(float(frame.any()), audio_time)


def assert_extra_hint(message: str, extra: str) -> None:
    assert f"uv add 'easycat[{extra}]'" in message
    assert f"uv sync --extra {extra} --group dev" in message
