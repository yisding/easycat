"""Decode recorded PCM, for the audio checks of a recording and for the debugger.

Only 16-bit and 32-bit samples. Recorded 8-bit audio is mu-law from a phone line, and reading
that as plain samples gives noise, so callers check :func:`is_supported_width` first.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import numpy.typing as npt

_DTYPES = {2: "<i2", 4: "<i4"}


def is_supported_width(sample_width: int) -> bool:
    return sample_width in _DTYPES


def full_scale(sample_width: int) -> int:
    """Return the largest value of a sample with *sample_width* bytes."""
    return 2 ** (8 * sample_width - 1) - 1


def decode_pcm_mono(pcm: bytes, *, sample_width: int, channels: int) -> npt.NDArray[Any]:
    """Return the samples, with the channels averaged. An incomplete frame at the end is dropped.

    Unsupported audio gives no samples.
    """
    if not is_supported_width(sample_width):
        return np.zeros(0, dtype=np.int16)
    dtype = _DTYPES[sample_width]
    frames = len(pcm) // (sample_width * channels)
    samples = np.frombuffer(pcm, dtype=dtype, count=frames * channels)
    if channels == 1:
        return samples
    # Rounding down instead would shift the audio below zero.
    return np.rint(samples.reshape(frames, channels).mean(axis=1)).astype(dtype)
