"""Silero VAD, with the bundled ONNX model."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any

from easycat._internal.extras import make_version_info, require_module
from easycat.audio.format import AudioChunk
from easycat.events import Event
from easycat.vad.base import MODEL_RATE, _VADBase

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

logger = logging.getLogger(__name__)

# The model takes 32 ms at one of these rates, plus the end of the frame before.
_FRAME_SAMPLES: dict[int, int] = {8000: 256, 16000: 512}
_CONTEXT_SAMPLES: dict[int, int] = {8000: 32, 16000: 64}
_MODEL_PATH = str(Path(__file__).parent / "models" / "silero_vad.onnx")


@dataclass
class _OnnxSessionEntry:
    session: Any
    owners: int


_ONNX_SESSION_CACHE: dict[tuple[int, str], _OnnxSessionEntry] = {}
_ONNX_SESSION_CACHE_LOCK = threading.Lock()


def _reset_onnx_session_cache_after_fork() -> None:
    global _ONNX_SESSION_CACHE, _ONNX_SESSION_CACHE_LOCK
    _ONNX_SESSION_CACHE = {}
    _ONNX_SESSION_CACHE_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_onnx_session_cache_after_fork)


def _acquire_onnx_session(model_path: str, onnxruntime: Any) -> tuple[tuple[int, str], Any]:
    """Return the ONNX session of a model file, which all instances share.

    It holds no state, and loading it takes time and memory.
    """
    cache_key = (os.getpid(), model_path)
    with _ONNX_SESSION_CACHE_LOCK:
        cached = _ONNX_SESSION_CACHE.get(cache_key)
        if cached is not None:
            cached.owners += 1
            return cache_key, cached.session

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1

        session = onnxruntime.InferenceSession(
            model_path, sess_options=opts, providers=["CPUExecutionProvider"]
        )
        _ONNX_SESSION_CACHE[cache_key] = _OnnxSessionEntry(session=session, owners=1)
        return cache_key, session


def _release_onnx_session(cache_key: tuple[int, str]) -> None:
    with _ONNX_SESSION_CACHE_LOCK:
        # Nothing to release in a child process, which starts with an empty cache.
        cached = _ONNX_SESSION_CACHE.get(cache_key)
        if cached is None:
            return
        cached.owners -= 1
        if cached.owners <= 0:
            del _ONNX_SESSION_CACHE[cache_key]


class _SileroOnnxModel:
    """The model, with the state that it carries from frame to frame."""

    _cache_key: tuple[int, str] | None = None

    def __init__(self, model_path: str) -> None:
        onnxruntime = require_module("onnxruntime", extra="silero-vad", purpose="Silero VAD ONNX")
        self._cache_key, self._session = _acquire_onnx_session(model_path, onnxruntime)
        self.reset_states()

    def reset_states(self) -> None:
        import numpy as np

        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        # The end of the frame before, at the same rate.
        self._context: npt.NDArray[np.float32] | None = None

    def close(self) -> None:
        """Release the ONNX session, which other instances may still use."""
        if self._cache_key is not None:
            _release_onnx_session(self._cache_key)
            self._cache_key = None
            self._session = None

    def __del__(self) -> None:
        self.close()

    def predict(self, samples: npt.NDArray[np.float32], sample_rate: int) -> float:
        """Return how likely one frame of :data:`_FRAME_SAMPLES` is speech, from 0 to 1."""
        import numpy as np

        context_size = _CONTEXT_SAMPLES[sample_rate]
        if self._context is None or self._context.shape[1] != context_size:
            self.reset_states()
            self._context = np.zeros((1, context_size), dtype=np.float32)

        model_input = np.concatenate([self._context, samples.reshape(1, -1)], axis=1)
        speech_prob, state = self._session.run(
            None,
            {
                "input": model_input,
                "state": self._state,
                "sr": np.asarray(sample_rate, dtype=np.int64),
            },
        )
        self._state = state.astype(np.float32, copy=False)
        self._context = model_input[:, -context_size:]
        return float(np.asarray(speech_prob).reshape(-1)[0])


class SileroVAD(_VADBase):
    """Voice activity detection with the bundled Silero model."""

    def __init__(self) -> None:
        super().__init__()
        # The rate of the audio in the buffer.
        self._buffer_rate = MODEL_RATE
        self._load_model()

    def _load_model(self) -> None:
        try:
            self._model = _SileroOnnxModel(_MODEL_PATH)
        except Exception as exc:
            raise RuntimeError(f"Failed to load Silero VAD model: {exc}") from exc
        logger.info("Silero VAD model loaded")

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        """Yield an event when speech starts or stops in PCM16 audio of any rate.

        8 and 16 kHz go to the model as they are, and other rates become 16 kHz.
        """
        if self._model is None:
            self._load_model()
        chunk = self._to_mono(chunk)
        rate = chunk.format.sample_rate
        if rate in _FRAME_SAMPLES:
            # After a change from another rate, the resampler still holds about 32 ms.
            self._buffer += self._audio_resampler.finish()
            pcm = chunk.data
        else:
            pcm = self._audio_resampler.process(chunk.data, rate)
            rate = MODEL_RATE

        if rate != self._buffer_rate:
            # One frame cannot hold two rates: run what is complete, and drop the rest.
            async for event in self._run_frames(
                _FRAME_SAMPLES[self._buffer_rate], self._buffer_rate
            ):
                yield event
            self._buffer = b""
            self._buffer_rate = rate

        self._buffer += pcm
        async for event in self._run_frames(_FRAME_SAMPLES[rate], rate):
            yield event

    def _detect(self, frame: npt.NDArray[np.int16], audio_time: Fraction) -> Iterator[Event]:
        # Not in a thread: a call takes about 0.1 ms, and there are 31 per second.
        speech_prob = self._model.predict(frame.astype("float32") / 32768.0, self._buffer_rate)
        return self._evaluate_speech(speech_prob, audio_time)

    async def warmup(self) -> None:
        """Run one silent frame, because the first call of the model is slow."""
        import numpy as np

        if self._model is None:
            return
        try:
            silence = np.zeros(_FRAME_SAMPLES[MODEL_RATE], dtype=np.float32)
            self._model.predict(silence, MODEL_RATE)
            self._model.reset_states()
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("Silero VAD warmup skipped: %s", exc)

    def reset(self) -> None:
        super().reset()
        if self._model is not None:
            self._model.reset_states()

    def close(self) -> None:
        if self._model is not None:
            self._model.close()
        super().close()

    def version_info(self) -> dict[str, str]:
        return make_version_info("silero", model="silero-vad-v6.2.1-onnx", package="onnxruntime")
