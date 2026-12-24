"""Silero VAD backend using the bundled ONNX runtime model."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Any

from easycat._internal.extras import require_module
from easycat.audio.convert import AudioFrameAligner, PCM16StreamResampler, to_mono_chunk
from easycat.audio.format import AudioChunk
from easycat.events import Event
from easycat.vad.base import _VADBase

logger = logging.getLogger(__name__)

# Silero v6.2.1 VAD accepts 8 kHz or 16 kHz mono audio via the ``sr`` input.
# Telephony transports feed 8 kHz natively; WebRTC / local mic typically
# arrives at 16 kHz (or is resampled there from higher rates).  Chunk and
# context sizes are fixed 32 ms windows at each rate.
_SILERO_SUPPORTED_RATES: tuple[int, ...] = (8000, 16000)
_SILERO_DEFAULT_RATE = 16000
_SILERO_FRAME_SAMPLES_AT: dict[int, int] = {8000: 256, 16000: 512}
_SILERO_CONTEXT_SAMPLES_AT: dict[int, int] = {8000: 32, 16000: 64}
_SILERO_ONNX_MODEL = Path(__file__).parent / "models" / "silero_vad.onnx"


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


def _silero_onnx_model_path() -> str:
    if not _SILERO_ONNX_MODEL.exists():
        raise RuntimeError(f"Bundled Silero VAD ONNX model file not found: {_SILERO_ONNX_MODEL}")
    return str(_SILERO_ONNX_MODEL)


def _acquire_onnx_session(model_path: str, onnxruntime: Any) -> tuple[tuple[int, str], Any]:
    """Load each immutable ONNX graph once while keeping VAD state per instance."""
    cache_key = (os.getpid(), model_path)
    with _ONNX_SESSION_CACHE_LOCK:
        cached = _ONNX_SESSION_CACHE.get(cache_key)
        if cached is not None:
            cached.owners += 1
            return cache_key, cached.session

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1

        providers = None
        available = onnxruntime.get_available_providers()
        if "CPUExecutionProvider" in available:
            providers = ["CPUExecutionProvider"]

        if providers is None:
            session = onnxruntime.InferenceSession(model_path, sess_options=opts)
        else:
            session = onnxruntime.InferenceSession(
                model_path,
                providers=providers,
                sess_options=opts,
            )
        _ONNX_SESSION_CACHE[cache_key] = _OnnxSessionEntry(session=session, owners=1)
        return cache_key, session


def _release_onnx_session(cache_key: tuple[int, str], session: Any) -> None:
    with _ONNX_SESSION_CACHE_LOCK:
        cached = _ONNX_SESSION_CACHE.get(cache_key)
        if cached is None or cached.session is not session:
            return
        cached.owners -= 1
        if cached.owners <= 0:
            del _ONNX_SESSION_CACHE[cache_key]


class _SileroOnnxModel:
    """Small ONNX-only Silero wrapper that mirrors the recurrent model contract."""

    def __init__(self, model_path: str) -> None:
        numpy = require_module("numpy", extra="silero-vad", purpose="Silero VAD ONNX")
        onnxruntime = require_module("onnxruntime", extra="silero-vad", purpose="Silero VAD ONNX")
        self._cache_key: tuple[int, str] | None = None
        self._session: Any = None
        self._numpy = numpy
        try:
            self._cache_key, self._session = _acquire_onnx_session(model_path, onnxruntime)
            self.reset_states()
        except Exception:
            self.close()
            raise

    def reset_states(self) -> None:
        np = self._numpy
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, 0), dtype=np.float32)
        self._last_sr = 0

    def close(self) -> None:
        """Release the onnxruntime InferenceSession handle."""
        cache_key = getattr(self, "_cache_key", None)
        session = getattr(self, "_session", None)
        if cache_key is not None and session is not None:
            _release_onnx_session(cache_key, session)
        self._cache_key = None
        self._session = None

    def __del__(self) -> None:
        self.close()

    def predict(self, samples: list[float], sample_rate: int) -> float:
        if sample_rate not in _SILERO_SUPPORTED_RATES:
            raise ValueError(
                f"Silero ONNX expects one of {_SILERO_SUPPORTED_RATES} Hz, got {sample_rate}"
            )
        expected_frame = _SILERO_FRAME_SAMPLES_AT[sample_rate]
        context_size = _SILERO_CONTEXT_SAMPLES_AT[sample_rate]

        np = self._numpy
        frame = np.asarray(samples, dtype=np.float32).reshape(1, -1)
        if frame.shape[-1] != expected_frame:
            raise ValueError(
                f"Silero ONNX at {sample_rate} Hz expects {expected_frame} samples, "
                f"got {frame.shape[-1]}"
            )

        if self._last_sr and self._last_sr != sample_rate:
            self.reset_states()
        if self._context.shape[1] == 0:
            self._context = np.zeros((frame.shape[0], context_size), dtype=np.float32)

        model_input = np.concatenate([self._context, frame], axis=1)
        outputs = self._session.run(
            None,
            {
                "input": model_input,
                "state": self._state,
                "sr": np.asarray(sample_rate, dtype=np.int64),
            },
        )
        speech_prob, next_state = outputs
        self._state = next_state.astype(np.float32, copy=False)
        self._context = model_input[:, -context_size:]
        self._last_sr = sample_rate
        return float(np.asarray(speech_prob).reshape(-1)[0])


class SileroVAD(_VADBase):
    """Voice activity detection using the Silero VAD model.

    Loads the bundled Silero VAD ONNX model and processes audio
    chunks to detect speech start/stop. Emits VADStartSpeaking and
    VADStopSpeaking events.

    Configurable parameters:
      - min_speech_duration_ms: minimum duration of speech to trigger start
      - min_silence_duration_ms: minimum silence to trigger stop
      - sensitivity: 0.0-1.0, higher = more sensitive (threshold = 1 - sensitivity)
    """

    def __init__(self) -> None:
        super().__init__()
        self._model: Any = None

        # Accumulation buffer for sub-frame chunks
        self._buffer: bytes = b""
        self._buffer_rate: int | None = None
        self._audio_resampler = PCM16StreamResampler(_SILERO_DEFAULT_RATE)
        self._source_frame_aligner = AudioFrameAligner()

        self._load_model()

    def _load_model(self) -> None:
        """Load the bundled Silero VAD ONNX model."""
        try:
            self._model = _SileroOnnxModel(_silero_onnx_model_path())
        except Exception as exc:
            raise RuntimeError(f"Failed to load Silero VAD model: {exc}") from exc
        logger.info("Silero VAD model loaded")

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        """Process an audio chunk and yield VAD events.

        The chunk must be mono PCM16; the byte stream is decoded as a flat
        int16 sequence. Interleaved multi-channel input is downmixed to mono
        first so frame boundaries and resampling stay correct.
        """
        chunk = self._source_frame_aligner.align(chunk)
        if chunk.format.channels > 1:
            chunk = to_mono_chunk(chunk)
        model_rate = chunk.format.sample_rate
        if model_rate in _SILERO_SUPPORTED_RATES:
            # Silero v6.2.1 handles 8 kHz and 16 kHz natively. A native-rate
            # chunk starts a new format segment, so take what the resampler
            # still holds instead of discarding ~32ms of audio (gh 1034).
            self._buffer += self._audio_resampler.finish()
            pcm = chunk.data
        else:
            # Anything else (24 k, 48 k, …) resamples to 16 kHz to preserve fidelity.
            pcm = self._audio_resampler.process(chunk.data, model_rate)
            model_rate = _SILERO_DEFAULT_RATE

        # A mid-stream 8k<->16k switch would concatenate old-rate remainder
        # bytes with new-rate bytes and slice at the new frame size, garbling
        # one boundary frame. Run the whole old-rate frames, then drop the
        # partial one instead of raising — VAD is continuous.
        if self._buffer_rate is not None and self._buffer_rate != model_rate:
            async for event in self._run_buffered_frames(self._buffer_rate):
                yield event
            self._buffer = b""
        self._buffer_rate = model_rate

        self._buffer += pcm
        async for event in self._run_buffered_frames(model_rate):
            yield event

    async def _run_buffered_frames(self, rate: int) -> AsyncIterator[Event]:
        """Run the model on every complete frame in the buffer."""
        import numpy as np

        frame_samples = _SILERO_FRAME_SAMPLES_AT[rate]
        frame_bytes = frame_samples * 2  # 2 bytes per PCM16 sample
        while len(self._buffer) >= frame_bytes:
            frame_data = self._buffer[:frame_bytes]
            self._buffer = self._buffer[frame_bytes:]
            float_samples = np.frombuffer(frame_data, dtype="<i2").astype(np.float32) / 32768.0

            # Run predict inline rather than via asyncio.to_thread: the ONNX
            # call is ~100us at ~31 frames/s (<0.5% of the 32ms frame budget),
            # so the ~40us thread-hop dispatch adds latency and a context
            # switch per frame without meaningfully freeing the event loop.
            speech_prob = self._model.predict(float_samples, rate)
            audio_time = self._advance_audio_time(frame_samples, rate)

            for event in self._evaluate_speech(speech_prob, audio_time):
                yield event

            # A transport may deliver many frames in one chunk (e.g. a buffered
            # WebSocket binary message), so yield to the event loop between
            # frames to keep the pipeline task from monopolizing it on a large
            # backlog.  Single-frame chunks (local mic) skip this entirely.
            if len(self._buffer) >= frame_bytes:
                await asyncio.sleep(0)

    async def warmup(self) -> None:
        """Prime the ONNX session with one zeroed 16 kHz frame.

        The first ``predict`` call pays the onnxruntime graph-allocation and
        kernel-compilation cost; running it on a silent 512-sample frame at
        startup keeps that cost off the first real turn.  State is reset
        afterwards so the warm frame does not leak into live detection.  All
        failures are swallowed — ``WarmupRunner`` re-raises, so a warmup
        error here must not abort ``Session.start()``.
        """
        if self._model is None:
            return
        try:
            frame = [0.0] * _SILERO_FRAME_SAMPLES_AT[_SILERO_DEFAULT_RATE]
            self._model.predict(frame, _SILERO_DEFAULT_RATE)
            self._model.reset_states()
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("Silero VAD warmup skipped: %s", exc)

    def reset(self) -> None:
        """Reset VAD internal state."""
        super().reset()
        self._audio_resampler.reset()
        self._source_frame_aligner.reset()
        self._buffer = b""
        self._buffer_rate = None
        if self._model is not None:
            try:
                self._model.reset_states()
            except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                pass

    def close(self) -> None:
        """Release the loaded model (onnxruntime session)."""
        super().close()
        self._source_frame_aligner.reset()
        self._buffer = b""
        self._buffer_rate = None

    def __del__(self) -> None:
        self.close()

    def version_info(self) -> dict[str, str]:
        sdk_ver = "unknown"
        try:
            sdk_ver = version("onnxruntime")
        except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
            pass
        return {
            "provider": "silero",
            "model": "silero-vad-v6.2.1-onnx",
            "api_version": "unknown",
            "sdk_version": sdk_ver,
        }
