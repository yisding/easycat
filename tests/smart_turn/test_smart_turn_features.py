"""The NumPy port of Whisper's features, against values from Transformers 5.13.1."""

from __future__ import annotations

import hashlib

import numpy as np
import pytest

from easycat.smart_turn._features import (
    SAMPLE_RATE,
    WINDOW_SAMPLES,
    WhisperFeatures,
    _hertz_to_mel,
    _log_mel_spectrogram,
    _mel_filter_bank,
    _mel_to_hertz,
)


@pytest.mark.parametrize(
    ("hertz", "mels"), [(0.0, 0.0), (500.0, 7.5), (1000.0, 15.0), (6400.0, 42.0)]
)
def test_the_mel_scale_goes_both_ways(hertz: float, mels: float) -> None:
    assert _hertz_to_mel(hertz) == pytest.approx(mels)
    assert _mel_to_hertz(np.array([mels])) == pytest.approx([hertz])


def test_the_mel_filters_match_transformers() -> None:
    # audio_utils.mel_filter_bank with norm="slaney" and mel_scale="slaney".
    expected = np.array(
        [
            [0.0, 0.0, 0.0, 0.0],
            [0.00060509576390204, 0.0007352135534891175, 0.0, 0.0],
            [0.0, 0.0003358614972034312, 0.00046726403337509203, 0.0],
            [0.0, 0.0, 0.00042571519645100484, 0.00012267497989052392],
            [0.0, 0.0, 0.00009680999238109699, 0.000299228830973115],
            [0.0, 0.0, 0.0, 0.00028431835628968985],
            [0.0, 0.0, 0.0, 0.0001895455708597932],
            [0.0, 0.0, 0.0, 0.00009477278542989652],
            [0.0, 0.0, 0.0, 0.0],
        ]
    )

    np.testing.assert_allclose(_mel_filter_bank(bins=9, bands=4), expected, rtol=1e-12, atol=1e-12)


def test_the_spectrogram_matches_one_computed_frame_by_frame() -> None:
    rng = np.random.default_rng(11)
    audio = rng.normal(size=1600).astype(np.float32)
    window = np.hanning(400)
    mel_filters = np.abs(rng.normal(size=(201, 80)))

    actual = _log_mel_spectrogram(audio, window=window, hop_samples=160, mel_filters=mel_filters)

    padded = np.pad(audio, 200, mode="reflect").astype(np.float64)
    energy = [
        np.abs(np.fft.rfft(padded[start : start + 400] * window)) ** 2
        for start in range(0, padded.size - 400 + 1, 160)
    ]
    expected = np.log10(np.maximum(1e-10, np.dot(mel_filters.T, np.array(energy).T)))
    assert actual.dtype == np.float32
    np.testing.assert_allclose(actual, expected, rtol=1e-5, atol=1e-5)


def test_the_features_match_transformers() -> None:
    time = np.arange(WINDOW_SAMPLES, dtype=np.float64) / SAMPLE_RATE
    audio = (
        0.37 * np.sin(2 * np.pi * (180 * time + 90 * time**2))
        + 0.13 * np.cos(2 * np.pi * 53 * time)
    ).astype(np.float32)

    actual = WhisperFeatures()(audio)

    assert actual.shape == (1, 80, 800)
    assert actual.dtype == np.float32
    # WhisperFeatureExtractor with 80 bands and 8 seconds. Even rounded, the oldest supported
    # NumPy and the current one give two results.
    digest = hashlib.sha256(np.round(actual, decimals=5).astype("<f4").tobytes()).hexdigest()
    assert digest in {
        "22f9490892ec2009dba6649ec4ddf727d7b4fcf0282cf4d582ba1817ac901d5f",
        "b8bc50559c9052ddb9d4bf3c7f2b7893c2e7b2251812ee7c87cec6bbe00ec967",
    }
