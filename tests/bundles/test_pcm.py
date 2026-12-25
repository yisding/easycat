"""Decoding recorded PCM."""

from __future__ import annotations

from array import array

import pytest

from easycat.bundles.pcm import decode_pcm_mono, full_scale, is_supported_width


def test_only_16_and_32_bit_samples_can_be_read() -> None:
    assert [width for width in range(-1, 9) if is_supported_width(width)] == [2, 4]
    assert full_scale(2) == 32_767
    assert full_scale(4) == 2_147_483_647


@pytest.mark.parametrize(
    ("typecode", "width", "samples"),
    [
        ("h", 2, [0, 1000, -2000, 32_767, -32_768]),
        ("i", 4, [0, 70_000, -70_000, 2_147_483_647, -2_147_483_648]),
    ],
)
def test_mono_samples_come_back_unchanged(typecode: str, width: int, samples: list[int]) -> None:
    pcm = array(typecode, samples).tobytes()
    assert decode_pcm_mono(pcm, sample_width=width, channels=1).tolist() == samples
    # Interleaved with itself, the average of the channels is the same again.
    stereo = array(typecode, [sample for sample in samples for _ in range(2)]).tobytes()
    assert decode_pcm_mono(stereo, sample_width=width, channels=2).tolist() == samples


def test_the_average_of_two_channels_is_rounded_and_not_cut_off() -> None:
    """(3, -4) is -0.5 and becomes 0. Cutting off would shift all audio below zero."""
    stereo = array("h", [3, -4, 3, 4]).tobytes()
    assert decode_pcm_mono(stereo, sample_width=2, channels=2).tolist() == [0, 4]


@pytest.mark.parametrize(
    ("pcm", "channels", "samples"),
    [
        (array("h", [5, 6]).tobytes() + b"\x01", 1, [5, 6]),
        (b"\x01\x02\x03", 2, []),
        (b"\x01", 1, []),
        (b"", 1, []),
    ],
)
def test_an_incomplete_frame_at_the_end_is_dropped(
    pcm: bytes, channels: int, samples: list[int]
) -> None:
    assert decode_pcm_mono(pcm, sample_width=2, channels=channels).tolist() == samples


@pytest.mark.parametrize("width", [1, 3])
def test_other_widths_give_no_samples_instead_of_noise(width: int) -> None:
    assert decode_pcm_mono(bytes(range(60)), sample_width=width, channels=1).tolist() == []
