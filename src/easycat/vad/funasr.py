"""FunASR FSMN-VAD, with the model and the runtime that come with EasyCat."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from easycat._internal.extras import get_package_version, make_version_info
from easycat._internal.numeric import require_positive_int
from easycat.events import Event
from easycat.vad.base import (
    DEFAULT_MIN_SILENCE_MS,
    DEFAULT_MIN_SPEECH_MS,
    DEFAULT_SENSITIVITY,
    MODEL_RATE,
    _VADBase,
)

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

logger = logging.getLogger(__name__)

FUNASR_DEFAULT_CHUNK_MS = 50
FUNASR_DEFAULT_MODEL = str(Path(__file__).parent / "models" / "funasr_fsmn_vad")


def _segment_pairs(value: Any) -> Iterator[tuple[int, int]]:
    """Flatten the nested lists of the runtime into ``(begin_ms, end_ms)`` pairs."""
    if isinstance(value, (list, tuple)):
        if len(value) == 2 and all(isinstance(item, (int, float)) for item in value):
            yield int(value[0]), int(value[1])
            return
        for item in value:
            yield from _segment_pairs(item)


class FunASROnnxVAD(_VADBase):
    """Voice activity detection with the FunASR FSMN-VAD model.

    The model reports where speech begins and ends, not a probability per frame. So
    ``sensitivity`` has no effect here. The model also waits for ``min_silence_duration_ms``
    itself, so the shared rules must not wait for it a second time.
    """

    def __init__(
        self,
        model_dir: str = FUNASR_DEFAULT_MODEL,
        *,
        chunk_size_ms: int = FUNASR_DEFAULT_CHUNK_MS,
        device_id: str | int = "-1",
        quantize: bool = False,
        intra_op_num_threads: int = 4,
    ) -> None:
        super().__init__()
        require_positive_int("chunk_size_ms", chunk_size_ms)
        require_positive_int("intra_op_num_threads", intra_op_num_threads)
        self._model_dir = model_dir
        self._device_id = device_id
        self._quantize = quantize
        self._intra_op_num_threads = intra_op_num_threads
        self._frame_samples = MODEL_RATE * chunk_size_ms // 1000
        self._in_speech = False
        self._model_silence_ms: float = DEFAULT_MIN_SILENCE_MS
        self._min_silence_duration_ms = 0
        self._load_model()

    def _load_model(self) -> None:
        from easycat.vad._funasr_runtime import FunASROnlineRuntime

        try:
            self._model = FunASROnlineRuntime(
                model_dir=self._model_dir,
                device_id=self._device_id,
                quantize=self._quantize,
                intra_op_num_threads=self._intra_op_num_threads,
                max_end_sil=self._model_silence_ms,
            )
        except ImportError as exc:
            raise RuntimeError(str(exc)) from exc
        except Exception as exc:
            raise RuntimeError(f"FunASR ONNX VAD initialization failed: {exc}") from exc
        logger.info("FunASR ONNX VAD initialized")

    def configure(
        self,
        *,
        min_speech_duration_ms: float = DEFAULT_MIN_SPEECH_MS,
        min_silence_duration_ms: float = DEFAULT_MIN_SILENCE_MS,
        sensitivity: float = DEFAULT_SENSITIVITY,
    ) -> None:
        super().configure(
            min_speech_duration_ms=min_speech_duration_ms,
            min_silence_duration_ms=min_silence_duration_ms,
            sensitivity=sensitivity,
        )
        self._threshold = 0.5
        self._min_silence_duration_ms = 0
        self._model_silence_ms = min_silence_duration_ms
        if self._model is not None:
            self._model.max_end_sil = min_silence_duration_ms

    def _detect(self, frame: npt.NDArray[np.int16], audio_time: Fraction) -> Iterator[Event]:
        try:
            segments = self._model(frame.astype("float32") / 32768.0)
        except Exception as exc:
            raise RuntimeError(f"FunASR ONNX VAD inference failed: {exc}") from exc
        return self._evaluate_segments(segments, audio_time)

    def _evaluate_segments(self, segments: Any, now: Fraction) -> Iterator[Event]:
        """Turn the segments of one frame into events. A side of -1 is not known yet."""
        pairs = list(_segment_pairs(segments))
        if not pairs:
            yield from self._evaluate_speech(1.0 if self._in_speech else 0.0, now)
        for begin_ms, end_ms in pairs:
            segment_end = now
            if begin_ms >= 0:
                self._in_speech = True
                yield from self._evaluate_speech(1.0, now)
            if end_ms >= 0:
                if 0 <= begin_ms <= end_ms:
                    segment_end = now + Fraction(end_ms - begin_ms, 1000)
                if self._in_speech:
                    yield from self._evaluate_speech(1.0, segment_end)
                self._in_speech = False
                yield from self._evaluate_speech(0.0, segment_end)

    def reset(self) -> None:
        super().reset()
        if self._model is not None:
            self._model.reset()

    def _drop_audio(self) -> None:
        super()._drop_audio()
        self._in_speech = False

    def version_info(self) -> dict[str, str]:
        bundled = self._model_dir == FUNASR_DEFAULT_MODEL
        return make_version_info(
            "funasr", model="funasr-fsmn-vad-bundled" if bundled else self._model_dir
        ) | {"sdk_version": f"in-tree-runtime/onnxruntime-{get_package_version('onnxruntime')}"}
