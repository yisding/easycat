"""The picture of a waveform."""

from __future__ import annotations

import struct
import zlib

import numpy as np
import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.debugger._waveform import _peaks, waveform_png

BACKGROUND, WAVE, CLIPPED = (18, 22, 30), (110, 168, 254), (224, 99, 90)


def _pcm(samples: list[int], dtype: str = "<i2") -> bytes:
    return np.array(samples, dtype=dtype).tobytes()


def _decode_png(png: bytes) -> np.ndarray:
    """Return the pixels, and check the structure of the file on the way."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    chunks = {}
    at = 8
    while at < len(png):
        (length,) = struct.unpack(">I", png[at : at + 4])
        tag, payload = png[at + 4 : at + 8], png[at + 8 : at + 8 + length]
        (checksum,) = struct.unpack(">I", png[at + 8 + length : at + 12 + length])
        assert checksum == zlib.crc32(tag + payload)
        chunks[tag] = payload
        at += 12 + length
    assert list(chunks) == [b"IHDR", b"IDAT", b"IEND"]
    width, height, bits, colour = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (bits, colour) == (8, 2)
    rows = np.frombuffer(zlib.decompress(chunks[b"IDAT"]), np.uint8).reshape(height, -1)
    assert not rows[:, 0].any()  # no row has a filter
    return rows[:, 1:].reshape(height, width, 3)


def _colours(image: np.ndarray, column: int) -> set[tuple[int, ...]]:
    return {tuple(pixel) for pixel in image[:, column].tolist()}


@pytest.mark.parametrize(("dtype", "width"), [("<i2", 2), ("<i4", 4)])
@pytest.mark.parametrize("columns", [1, 3, 8, 600, 2000])
def test_each_column_has_the_lowest_and_highest_sample_of_its_part(
    dtype: str, width: int, columns: int
) -> None:
    limit = 2 ** (8 * width - 1)
    samples = np.random.default_rng(1234).integers(-limit, limit, 1001).tolist()

    low, high = _peaks(_pcm(samples, dtype), AudioFormat(16_000, 1, width), columns)

    parts = []
    for column in range(columns):
        start, end = column * 1001 // columns, (column + 1) * 1001 // columns
        parts.append(samples[start : max(end, start + 1)])
    assert low.tolist() == [min(part) for part in parts]
    assert high.tolist() == [max(part) for part in parts]


def test_the_wave_goes_from_the_lowest_to_the_highest_sample() -> None:
    # The first column has a loud sound, and the second half of it.
    image = _decode_png(
        waveform_png(_pcm([-4000, 4000, -2000, 2000]), PCM16_MONO_16K, width=2, height=8)
    )
    is_wave = (image == WAVE).all(axis=2)
    assert is_wave[:, 0].tolist() == [True] * 8
    assert is_wave[:, 1].tolist() == [False, False, True, True, True, True, True, False]
    assert (image[~is_wave] == BACKGROUND).all()


def test_only_a_column_at_full_scale_is_red() -> None:
    near = 29_490  # 90% of full scale
    pcm = _pcm([-near, near, -32768, 32767])
    image = _decode_png(waveform_png(pcm, PCM16_MONO_16K, width=2, height=8))
    assert _colours(image, 0) == {WAVE}
    assert CLIPPED in _colours(image, 1)


def test_quiet_audio_is_not_red_although_it_fills_the_height() -> None:
    image = _decode_png(waveform_png(_pcm([-40, 40] * 8), PCM16_MONO_16K, width=4, height=8))
    for column in range(4):
        assert _colours(image, column) == {WAVE}


@pytest.mark.parametrize("pcm", [b"", bytes(320)])
def test_silence_is_a_line_in_the_middle(pcm: bytes) -> None:
    image = _decode_png(waveform_png(pcm, PCM16_MONO_16K, width=10, height=8))
    assert (image[4] == WAVE).all()
    assert (np.delete(image, 4, axis=0) == BACKGROUND).all()


def test_stereo_is_drawn_as_the_average_of_its_channels() -> None:
    stereo = _pcm([100, 300, -100, -300])
    low, high = _peaks(stereo, AudioFormat(16_000, 2, 2), 2)
    assert low.tolist() == high.tolist() == [200, -200]
