"""The input of the smart-turn model: a Whisper log-mel spectrogram.

A port to NumPy of what Smart Turn needs from HuggingFace Transformers (``audio_utils.py`` and
Whisper's ``feature_extraction_whisper.py``, Apache 2.0), without PyTorch. See
LICENSE.transformers in this package. Import this module only when the model loads, because
it needs NumPy right away.
"""

from __future__ import annotations

import numpy as np
import numpy.typing as npt

SAMPLE_RATE = 16_000
#: The model looks at exactly 8 seconds.
WINDOW_SAMPLES = 8 * SAMPLE_RATE

_FFT_SAMPLES = 400
_HOP_SAMPLES = 160
_MEL_BANDS = 80
_MAX_FREQUENCY = 8000.0

# The mel scale is linear up to 1000 Hz, which is 15 mel, and logarithmic above it.
_LINEAR_HZ_PER_MEL = 200.0 / 3.0
_LOG_START_HZ = 1000.0
_LOG_START_MEL = 15.0
_LOG_STEP = np.log(6.4) / 27.0


def _hertz_to_mel(hertz: float) -> float:
    if hertz < _LOG_START_HZ:
        return hertz / _LINEAR_HZ_PER_MEL
    return float(_LOG_START_MEL + np.log(hertz / _LOG_START_HZ) / _LOG_STEP)


def _mel_to_hertz(mels: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    return np.where(
        mels < _LOG_START_MEL,
        mels * _LINEAR_HZ_PER_MEL,
        _LOG_START_HZ * np.exp(_LOG_STEP * (mels - _LOG_START_MEL)),
    )


def _mel_filter_bank(*, bins: int, bands: int) -> npt.NDArray[np.float64]:
    """Return the weight of every FFT bin in every mel band, as ``(bins, bands)``."""
    # Each band is a triangle from the center of the band before to that of the next one.
    centers = _mel_to_hertz(np.linspace(0.0, _hertz_to_mel(_MAX_FREQUENCY), bands + 2))
    slopes = centers[np.newaxis, :] - np.linspace(0, _MAX_FREQUENCY, bins)[:, np.newaxis]
    widths = np.diff(centers)
    down = -slopes[:, :-2] / widths[:-1]
    up = slopes[:, 2:] / widths[1:]
    triangles = np.maximum(0.0, np.minimum(down, up))
    # A wide band must not weigh more than a narrow one.
    return triangles * (2.0 / (centers[2:] - centers[:-2]))


def _log_mel_spectrogram(
    audio: npt.NDArray[np.float32],
    *,
    window: npt.NDArray[np.float64],
    hop_samples: int,
    mel_filters: npt.NDArray[np.float64],
) -> npt.NDArray[np.float32]:
    """Return the base-10 log energy of every mel band over time, as ``(bands, frames)``."""
    frame_samples = len(window)
    padded = np.pad(audio, frame_samples // 2, mode="reflect").astype(np.float64)
    frames = np.lib.stride_tricks.sliding_window_view(padded, frame_samples)[::hop_samples]
    # Whisper computed this in single precision, and the model learned from that.
    spectrum = np.fft.rfft(frames * window, axis=1).astype(np.complex64, copy=False)
    power = np.abs(spectrum, dtype=np.float64) ** 2.0
    # ``np.dot`` would use a pool of BLAS threads, which then competes with the threads of the
    # model. That makes some decisions slow, and this einsum runs in one thread.
    mel = np.einsum("ij,jk->ik", mel_filters.T, power.T, optimize=False)
    return np.log10(np.maximum(1e-10, mel)).astype(np.float32)


class WhisperFeatures:
    """Turns one window of audio into the input of the model."""

    def __init__(self) -> None:
        self._window = np.hanning(_FFT_SAMPLES + 1)[:-1]
        self._mel_filters = _mel_filter_bank(bins=1 + _FFT_SAMPLES // 2, bands=_MEL_BANDS)

    def __call__(self, audio: npt.NDArray[np.float32]) -> npt.NDArray[np.float32]:
        """Take :data:`WINDOW_SAMPLES` samples, and return an array of ``(1, 80, 800)``."""
        audio = (audio - audio.mean()) / np.sqrt(audio.var() + 1e-7)
        log_mel = _log_mel_spectrogram(
            audio, window=self._window, hop_samples=_HOP_SAMPLES, mel_filters=self._mel_filters
        )[:, :-1]
        log_mel = np.maximum(log_mel, log_mel.max() - 8.0)
        return ((log_mel + 4.0) / 4.0).astype(np.float32)[np.newaxis, :, :]
