"""Draw a waveform as a PNG image."""

from __future__ import annotations

import struct
import zlib

import numpy as np

from easycat.audio.format import AudioFormat
from easycat.bundles.pcm import decode_pcm_mono, full_scale

_BACKGROUND = (18, 22, 30)
_WAVE = (110, 168, 254)
_CLIPPED = (224, 99, 90)


def waveform_png(pcm: bytes, fmt: AudioFormat, *, width: int, height: int) -> bytes:
    """Return a picture of the audio. Columns that touch full scale are red.

    The loudest column fills the height, so quiet audio is easy to see as well.
    """
    low, high = _peaks(pcm, fmt, width)
    loudest = np.maximum(-low, high)
    middle = height // 2
    scale = middle / max(1.0, loudest.max())
    rows = np.arange(height)[:, None]
    wave = (rows >= middle - np.rint(high * scale)) & (rows <= middle - np.rint(low * scale))
    clipped = loudest >= 0.99 * full_scale(fmt.sample_width)

    image = np.full((height, width, 3), _BACKGROUND, dtype=np.uint8)
    image[wave] = _WAVE
    image[wave & clipped] = _CLIPPED
    return _png(image)


def _peaks(pcm: bytes, fmt: AudioFormat, columns: int) -> tuple[np.ndarray, np.ndarray]:
    """Return the lowest and the highest sample of each column."""
    samples = decode_pcm_mono(pcm, sample_width=fmt.sample_width, channels=fmt.channels)
    if not len(samples):
        return np.zeros(columns), np.zeros(columns)
    starts = np.arange(columns) * len(samples) // columns
    low, high = np.minimum.reduceat(samples, starts), np.maximum.reduceat(samples, starts)
    return low.astype(np.float64), high.astype(np.float64)


def _png(image: np.ndarray) -> bytes:
    height, width, _ = image.shape
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8 bits, red-green-blue
    # Each row starts with the number of its filter. 0 is no filter.
    rows = np.pad(image.reshape(height, -1), ((0, 0), (1, 0)))
    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            _png_chunk(b"IHDR", header),
            _png_chunk(b"IDAT", zlib.compress(rows.tobytes(), 9)),
            _png_chunk(b"IEND", b""),
        )
    )


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    body = tag + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))
