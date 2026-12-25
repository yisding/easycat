"""TEN VAD, from the ``ten-vad`` package.

EasyCat does not ship the model, because its license does not allow that. Whoever accepts the
license installs it with ``easycat[ten-vad]``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from fractions import Fraction
from typing import TYPE_CHECKING

from easycat._internal.extras import make_version_info, require_module
from easycat.events import Event
from easycat.vad.base import _VADBase

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

logger = logging.getLogger(__name__)

_TEN_HOP_SAMPLES = 256
# TEN reports higher probabilities than the other models, so it needs a threshold of 0.6.
TEN_DEFAULT_SENSITIVITY = 0.4


class TenVAD(_VADBase):
    """Voice activity detection with TEN VAD."""

    def __init__(self, hop_size: int = _TEN_HOP_SAMPLES) -> None:
        super().__init__()
        self._frame_samples = hop_size
        self._load_model()

    def _load_model(self) -> None:
        try:
            ten_vad = require_module("ten_vad", extra="ten-vad", purpose="TEN VAD")
        except ImportError as exc:
            raise RuntimeError(str(exc)) from exc
        try:
            self._model = ten_vad.TenVad(hop_size=self._frame_samples, threshold=0.5)
        except Exception as exc:
            raise RuntimeError(
                "If you are on macOS/Windows, install a recent ten-vad build "
                f"with ONNX support. Original error: {exc}"
            ) from exc
        logger.info("TEN VAD initialized")

    def _detect(self, frame: npt.NDArray[np.int16], audio_time: Fraction) -> Iterator[Event]:
        # A copy, because the package only takes an array that it could write to.
        speech_prob, _ = self._model.process(frame.copy())
        return self._evaluate_speech(float(speech_prob), audio_time)

    def version_info(self) -> dict[str, str]:
        return make_version_info("ten", model="ten-vad", package="ten-vad")
