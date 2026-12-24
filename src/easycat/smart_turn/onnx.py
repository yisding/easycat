"""Smart-turn provider backed by the bundled ONNX model.

ONNX inference is synchronous, so it runs in a thread executor to avoid
blocking the event loop.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sys
import threading
from typing import Any

from easycat._internal.extras import require_module
from easycat._internal.numeric import require_finite_positive_float, require_probability
from easycat.audio.convert import resample, to_mono
from easycat.audio.format import AudioChunk
from easycat.smart_turn._features import _WhisperFeatureExtractorNP
from easycat.smart_turn._resources import _intra_op_thread_count
from easycat.smart_turn.base import SmartTurnResult

logger = logging.getLogger(__name__)


class SmartTurnONNX:
    """Smart-turn provider using the ONNX model.

    Lazy-loads the ONNX model and a NumPy Whisper frontend on first use.
    Inference runs in a thread executor because ONNX Runtime is synchronous.

    Requires: numpy, onnxruntime
    """

    _SAMPLE_RATE = 16000
    _MAX_AUDIO_SECONDS = 8.0
    _MAX_AUDIO_SAMPLES = int(_SAMPLE_RATE * _MAX_AUDIO_SECONDS)

    def __init__(
        self,
        model_path: str,
        threshold: float = 0.5,
        *,
        timeout_s: float = 2.0,
        max_audio_seconds: float = _MAX_AUDIO_SECONDS,
    ) -> None:
        timeout_s = require_finite_positive_float("timeout_s", timeout_s)
        max_audio_seconds = require_finite_positive_float("max_audio_seconds", max_audio_seconds)
        max_audio_samples = self._SAMPLE_RATE * max_audio_seconds
        if (
            not math.isfinite(max_audio_samples)
            or max_audio_samples < 1
            or max_audio_samples > sys.maxsize
        ):
            raise ValueError(
                "max_audio_seconds must produce a positive, representable audio window"
            )

        self._model_path = model_path
        self._threshold = require_probability("threshold", threshold)
        self._timeout_s = timeout_s
        self._max_audio_samples = int(max_audio_samples)
        self._session: Any = None  # ort.InferenceSession (lazy)
        self._feature_extractor: Any = None  # NumPy Whisper frontend (lazy)
        self._np: Any = None  # numpy module (lazy)
        self._detect_semaphore = asyncio.Semaphore(1)
        # A *thread* lock, not an asyncio one: ``_ensure_loaded()`` only ever
        # runs inside ``loop.run_in_executor`` workers (``_warmup_sync`` and
        # ``_detect_sync``), never on the event loop, so holding it cannot
        # stall the loop.
        self._load_lock = threading.Lock()

    async def warmup(self) -> None:
        """Load the ONNX model and run one dummy inference up front.

        The first inference pays the model-load and onnxruntime
        graph-allocation cost; running it on zeroed audio at startup keeps
        that cold-start cost off the first real endpoint decision.  Inference
        is synchronous, so it runs in a thread executor.  All failures are
        swallowed — ``WarmupRunner`` re-raises, so a load error here must not
        abort ``Session.start()``.
        """
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._warmup_sync)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("Smart-turn warmup skipped: %s", exc)

    def _warmup_sync(self) -> None:
        """Load the model and run one zeroed-audio inference.  Runs in a thread."""
        self._ensure_loaded()
        audio = self._np.zeros(self._max_audio_samples, dtype=self._np.float32)
        self._predict_sync(audio)

    def _ensure_loaded(self) -> None:
        """Lazy-load model and feature extractor on first inference.

        Runs in a worker thread, reached from both ``warmup()`` and
        ``detect()``.  ``warmup()`` never acquires ``_detect_semaphore``, so
        ``_load_lock`` is the only exclusion between them: without it a
        provider shared across sessions could build the ~8 MB model twice and
        let one build overwrite the other's session.  The unlocked fast path
        keeps the steady-state per-detect cost at a single attribute read.
        """
        if self._session is not None:
            return

        with self._load_lock:
            if self._session is not None:
                return
            self._load_locked()

    def _load_locked(self) -> None:
        """Build the runtime pieces while holding ``_load_lock``."""
        np_module = require_module(
            "numpy",
            extra="smart-turn",
            purpose="Smart-turn endpoint detection",
        )
        ort = require_module(
            "onnxruntime",
            extra="smart-turn",
            purpose="Smart-turn endpoint detection",
        )

        so = ort.SessionOptions()
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        so.inter_op_num_threads = 1
        so.intra_op_num_threads = _intra_op_thread_count()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(self._model_path, sess_options=so)
        feature_extractor = _WhisperFeatureExtractorNP(np=np_module, chunk_length=8)

        # Publish ``_session`` last: it is the unlocked fast-path guard, so a
        # racing caller that skips the lock must never observe it set while
        # ``_np`` or ``_feature_extractor`` are still ``None``.
        self._np = np_module
        self._feature_extractor = feature_extractor
        self._session = session
        logger.info("Smart-turn model loaded from %s", self._model_path)

    def _chunks_to_float32_16k(self, chunks: list[AudioChunk]) -> Any:
        """Convert only the trailing model window to a float32 16 kHz array."""
        np = self._np
        if not chunks:
            return np.zeros(0, dtype=np.float32)

        remaining_samples = self._max_audio_samples
        reversed_chunks: list[tuple[bytes, int]] = []

        for chunk in reversed(chunks):
            if remaining_samples <= 0:
                break

            data = chunk.data
            source_rate = chunk.format.sample_rate
            frame_size = chunk.format.frame_size
            if frame_size <= 0 or source_rate <= 0:
                continue

            source_sample_budget = max(1, int((remaining_samples * source_rate + 15999) // 16000))
            source_samples = len(data) // frame_size
            if source_samples > source_sample_budget:
                data = data[-source_sample_budget * frame_size :]
                source_samples = source_sample_budget
            if not data or source_samples <= 0:
                continue

            if chunk.format.channels > 1:
                data = to_mono(data, chunk.format.channels)
            reversed_chunks.append((data, source_rate))
            converted_samples = int(source_samples * 16000 / source_rate)
            remaining_samples -= min(remaining_samples, converted_samples)

        if not reversed_chunks:
            return np.zeros(0, dtype=np.float32)

        # The common 8-second / 20-ms workload contains ~400 chunks. Group
        # adjacent chunks with the same source rate and cross the Python/NumPy
        # boundary once per rate segment rather than once per frame.
        converted_groups: list[Any] = []
        grouped_bytes: list[bytes] = []
        grouped_rate: int | None = None

        def convert_group() -> None:
            if grouped_rate is None or not grouped_bytes:
                return
            payload = b"".join(grouped_bytes)
            if grouped_rate != 16000:
                payload = resample(payload, grouped_rate, 16000)
            samples = np.frombuffer(payload, dtype=np.int16).astype(np.float32) / 32768.0
            converted_groups.append(samples)

        for data, source_rate in reversed(reversed_chunks):
            if grouped_rate is not None and source_rate != grouped_rate:
                convert_group()
                grouped_bytes = []
            grouped_rate = source_rate
            grouped_bytes.append(data)
        convert_group()

        audio = np.concatenate(converted_groups)
        if len(audio) > self._max_audio_samples:
            audio = audio[-self._max_audio_samples :]
        return audio

    def _predict_sync(self, audio_array: Any) -> SmartTurnResult:
        """Run ONNX inference synchronously.  Called from thread executor."""
        np = self._np
        max_samples = self._max_audio_samples

        if len(audio_array) > max_samples:
            audio_array = audio_array[-max_samples:]
        # Smart-turn classifies the *trailing* model window, so short turns are
        # zero-padded at the front: the most recent sample must sit at index -1.
        # Right-padding would append seconds of digital silence after the
        # speech, which the model reads as a finished turn whatever was said.
        # Pad to at least the extractor's fixed window so a ``max_audio_seconds``
        # below it does not fall back to the extractor's internal right-padding.
        window_samples = max(max_samples, self._feature_extractor.n_samples)
        if len(audio_array) < window_samples:
            padding = window_samples - len(audio_array)
            audio_array = np.pad(audio_array, (padding, 0), mode="constant", constant_values=0)

        input_features = self._feature_extractor(
            audio_array,
            sampling_rate=16000,
            do_normalize=True,
        )

        outputs = self._session.run(None, {"input_features": input_features})
        probability = outputs[0][0].item()
        # Strict-greater boundary: probability *equal* to the threshold counts
        # as incomplete (prediction=0).  With the default threshold of 0.5 a
        # probability of exactly 0.5 therefore stays incomplete.  Callers that
        # need a different decision point can either set ``threshold`` here or,
        # at the TurnManager layer, decide on ``probability`` directly.
        prediction = 1 if probability > self._threshold else 0

        return SmartTurnResult(prediction=prediction, probability=probability)

    def _detect_sync(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        """Load, preprocess, and infer synchronously inside the bounded worker."""
        self._ensure_loaded()
        audio_array = self._chunks_to_float32_16k(audio_chunks)

        if len(audio_array) == 0:
            return SmartTurnResult(prediction=0, probability=0.0)

        return self._predict_sync(audio_array)

    def _release_detect_semaphore(self, future: asyncio.Future[Any]) -> None:
        # Consume any exception the worker raised after the coroutine had already
        # returned its timeout/cancel fallback.  Retrieving ``future.exception()``
        # clears asyncio's ``_log_traceback`` flag, so a late failure no longer
        # surfaces as a "Future exception was never retrieved" message at GC.
        # Guard ``cancelled()`` because ``exception()`` raises ``CancelledError``
        # on a cancelled future.
        if not future.cancelled():
            exc = future.exception()
            if exc is not None:
                logger.debug("Smart-turn worker failed after timeout/cancel: %r", exc)
        self._detect_semaphore.release()

    async def detect(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        """Classify accumulated turn audio as complete or incomplete.

        Only one smart-turn job may run at a time.  Cancellation or timeout of
        this coroutine does not stop an already-running executor thread, so the
        semaphore is released from the executor future's completion callback when
        that happens.  This prevents repeated VAD stop/start cycles from piling
        up costly ONNX jobs.
        """
        try:
            await asyncio.wait_for(self._detect_semaphore.acquire(), timeout=self._timeout_s)
        except TimeoutError:
            logger.warning("Smart-turn detection skipped while another detection is still running")
            return SmartTurnResult(prediction=0, probability=0.0)

        loop = asyncio.get_running_loop()
        try:
            future = loop.run_in_executor(None, self._detect_sync, list(audio_chunks))
        except BaseException:
            # Scheduling can fail synchronously (for example when the default
            # executor has already shut down).  The slot was acquired above,
            # but the normal try/finally below has not started yet, so release
            # it here rather than permanently skipping every later detection.
            self._detect_semaphore.release()
            raise
        release_now = True
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=self._timeout_s)
        except TimeoutError:
            logger.warning("Smart-turn detection timed out after %.2fs", self._timeout_s)
            release_now = False
            future.add_done_callback(self._release_detect_semaphore)
            return SmartTurnResult(prediction=0, probability=0.0)
        except asyncio.CancelledError:
            release_now = False
            future.add_done_callback(self._release_detect_semaphore)
            raise
        finally:
            if release_now:
                self._detect_semaphore.release()


# ── Configuration & factory ────────────────────────────────────────
