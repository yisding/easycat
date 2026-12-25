"""Smart-turn provider backed by the bundled ONNX model."""

from __future__ import annotations

import asyncio
import logging
import threading
from itertools import groupby
from typing import TYPE_CHECKING, Any

from easycat._internal.extras import require_module
from easycat._internal.numeric import require_finite_positive_float, require_probability
from easycat.audio.convert import resample, to_mono
from easycat.audio.format import AudioChunk
from easycat.smart_turn._resources import _intra_op_thread_count
from easycat.smart_turn.base import SmartTurnResult

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

logger = logging.getLogger(__name__)

_SAMPLE_RATE = 16_000
_MODEL_SECONDS = 8.0
# What :meth:`SmartTurnONNX.detect` answers when it cannot tell. Silence then ends the turn.
_UNDECIDED = SmartTurnResult(prediction=0, probability=0.0)


class SmartTurnONNX:
    """Tells from the last seconds of audio whether the caller finished.

    The model loads on first use, or in :meth:`warmup`. It needs ``easycat[smart-turn]``. All
    of its work runs in a thread, because the model blocks while it computes.
    """

    def __init__(
        self,
        model_path: str,
        threshold: float = 0.5,
        *,
        timeout_s: float = 2.0,
        max_audio_seconds: float = _MODEL_SECONDS,
    ) -> None:
        require_finite_positive_float("max_audio_seconds", max_audio_seconds)
        # The model does not look further back than its window.
        self._max_audio_samples = int(min(max_audio_seconds, _MODEL_SECONDS) * _SAMPLE_RATE)
        if self._max_audio_samples == 0:
            raise ValueError("max_audio_seconds is shorter than one audio sample")
        self._timeout_s = require_finite_positive_float("timeout_s", timeout_s)
        self._threshold = require_probability("threshold", threshold)
        self._model_path = model_path
        self._features: Any = None
        self._session: Any = None
        # Warm-up and detection run in two threads, and only one may load the model.
        self._load_lock = threading.Lock()
        # One detection at a time, so that a caller who pauses often cannot pile them up.
        self._detect_semaphore = asyncio.Semaphore(1)

    async def warmup(self) -> None:
        """Load the model and run it once, because the first run is slow.

        A failure is not raised here. The first detection meets it again, and then silence
        ends the turn.
        """
        try:
            await asyncio.get_running_loop().run_in_executor(None, self._warmup_sync)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("Smart-turn warmup skipped: %s", exc)

    def _warmup_sync(self) -> None:
        import numpy as np

        self._ensure_loaded()
        self._predict_sync(np.zeros(self._max_audio_samples, dtype=np.float32))

    async def detect(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        """Classify the audio of a turn as complete or incomplete.

        Without an answer in time, the result is "incomplete" with a probability of 0.
        """
        try:
            await asyncio.wait_for(self._detect_semaphore.acquire(), timeout=self._timeout_s)
        except TimeoutError:
            logger.warning("Smart-turn detection skipped while another detection is still running")
            return _UNDECIDED

        try:
            worker = asyncio.get_running_loop().run_in_executor(
                None, self._detect_sync, list(audio_chunks)
            )
        except BaseException:
            self._detect_semaphore.release()
            raise
        # A timeout or a cancel does not stop the thread, so the next detection has to wait
        # until this one is really done.
        worker.add_done_callback(self._worker_done)
        try:
            return await asyncio.wait_for(asyncio.shield(worker), timeout=self._timeout_s)
        except TimeoutError:
            logger.warning("Smart-turn detection timed out after %.2fs", self._timeout_s)
            return _UNDECIDED

    def _worker_done(self, worker: asyncio.Future[SmartTurnResult]) -> None:
        # Read the exception, or asyncio logs an error when nobody waits for the worker anymore.
        if not worker.cancelled() and (exc := worker.exception()) is not None:
            logger.debug("Smart-turn worker failed: %r", exc)
        self._detect_semaphore.release()

    # ── In the thread ─────────────────────────────────────────────

    def _detect_sync(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        self._ensure_loaded()
        audio = self._trailing_audio(audio_chunks)
        return self._predict_sync(audio) if len(audio) else _UNDECIDED

    def _ensure_loaded(self) -> None:
        with self._load_lock:
            if self._session is not None:
                return
            ort = require_module(
                "onnxruntime", extra="smart-turn", purpose="Smart-turn endpoint detection"
            )
            from easycat.smart_turn._features import WhisperFeatures

            options = ort.SessionOptions()
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            options.inter_op_num_threads = 1
            options.intra_op_num_threads = _intra_op_thread_count()
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._features = WhisperFeatures()
            self._session = ort.InferenceSession(self._model_path, sess_options=options)
            logger.info("Smart-turn model loaded from %s", self._model_path)

    def _trailing_audio(self, chunks: list[AudioChunk]) -> npt.NDArray[np.float32]:
        """Return the end of the audio, as mono at 16 kHz and no longer than needed."""
        import numpy as np

        missing = self._max_audio_samples
        parts: list[npt.NDArray[np.int16]] = [np.zeros(0, dtype=np.int16)]
        # Resample all chunks of one rate together. That is faster than one by one, and leaves
        # no seams between them.
        for rate, group in groupby(reversed(chunks), key=lambda chunk: chunk.format.sample_rate):
            wanted = -(-missing * rate // _SAMPLE_RATE)
            pcm: list[bytes] = []
            for chunk in group:
                pcm.append(to_mono(chunk.data, chunk.format.channels)[-wanted * 2 :])
                wanted -= len(pcm[-1]) // 2
                if wanted <= 0:
                    break
            converted = resample(b"".join(reversed(pcm)), rate, _SAMPLE_RATE)
            parts.append(np.frombuffer(converted, dtype="<i2"))
            missing -= len(parts[-1])
            if missing <= 0:
                break
        audio = np.concatenate(parts[::-1])[-self._max_audio_samples :]
        return audio.astype(np.float32) / 32768.0

    def _predict_sync(self, audio: npt.NDArray[np.float32]) -> SmartTurnResult:
        import numpy as np

        # The model asks whether speech ends at the end of its window. So silence goes in
        # front of a short turn: behind it, every turn would look finished.
        padding = int(_MODEL_SECONDS * _SAMPLE_RATE) - len(audio)
        features = self._features(np.pad(audio, (padding, 0)))
        [[output]] = self._session.run(None, {"input_features": features})
        probability = output.item()
        return SmartTurnResult(
            prediction=int(probability > self._threshold), probability=probability
        )
