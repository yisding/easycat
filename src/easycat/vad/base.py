"""What the VAD backends share: the start and stop rules, and the frame loop."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from easycat._internal.numeric import require_non_negative_number, require_probability
from easycat.audio.convert import AudioFrameAligner, PCM16StreamResampler, to_mono_chunk
from easycat.audio.format import AudioChunk
from easycat.events import Event, VADStartSpeaking, VADStopSpeaking

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

VADBackend: TypeAlias = Literal["auto", "silero", "funasr", "ten"]

DEFAULT_MIN_SPEECH_MS = 250
DEFAULT_MIN_SILENCE_MS = 50
DEFAULT_SENSITIVITY = 0.5

# The rate of the models. Silero also has one for 8 kHz.
MODEL_RATE = 16_000


def _elapsed_meets(start: Fraction, now: Fraction, min_ms: float) -> bool:
    """Return whether ``now - start``, in seconds, reaches ``min_ms``."""
    return (now - start) * 1000 >= Fraction(min_ms)


class _VADBase:
    """Base class of the VAD backends.

    :meth:`process` cuts the audio into the frames of the model, a backend answers for each
    frame in :meth:`_detect`, and :meth:`_evaluate_speech` turns the answers into events.
    """

    # Samples per frame of the model, set by the backend.
    _frame_samples: int
    # ``None`` before the backend loads its model and after close().
    _model: Any = None

    def __init__(self) -> None:
        self._threshold = 1.0 - DEFAULT_SENSITIVITY
        self._min_speech_duration_ms: float = DEFAULT_MIN_SPEECH_MS
        self._min_silence_duration_ms: float = DEFAULT_MIN_SILENCE_MS

        self._is_speaking = False
        self._speech_start_time: Fraction | None = None
        self._silence_start_time: Fraction | None = None
        self._speech_confirmed = False
        # The durations above are measured in audio and not in clock time, because many
        # frames can come in at once. An exact sum, because a float drifts, and then the
        # events depend on how much audio came before.
        self._audio_time = Fraction(0)

        self._source_frame_aligner = AudioFrameAligner()
        self._audio_resampler = PCM16StreamResampler(MODEL_RATE)
        # Mono PCM16 at the rate of the model, shorter than one frame between two chunks.
        self._buffer = b""

    def configure(
        self,
        *,
        min_speech_duration_ms: float = DEFAULT_MIN_SPEECH_MS,
        min_silence_duration_ms: float = DEFAULT_MIN_SILENCE_MS,
        sensitivity: float = DEFAULT_SENSITIVITY,
    ) -> None:
        """Set how much speech starts a turn, how much silence ends it, and how sure to be."""
        require_non_negative_number("min_speech_duration_ms", min_speech_duration_ms)
        require_non_negative_number("min_silence_duration_ms", min_silence_duration_ms)
        require_probability("sensitivity", sensitivity)

        self._min_speech_duration_ms = min_speech_duration_ms
        self._min_silence_duration_ms = min_silence_duration_ms
        self._threshold = 1.0 - sensitivity

    # ── Hooks of a backend ────────────────────────────────────────

    def _load_model(self) -> None:
        """Set ``self._model``, or raise ``RuntimeError`` when it cannot run here."""
        raise NotImplementedError

    def _detect(self, frame: npt.NDArray[np.int16], audio_time: Fraction) -> Iterator[Event]:
        """Run the model on one frame that ends at *audio_time*."""
        raise NotImplementedError

    # ── Frame loop ────────────────────────────────────────────────

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        """Yield an event when speech starts or stops in PCM16 audio of any rate."""
        if self._model is None:
            self._load_model()
        chunk = self._to_mono(chunk)
        self._buffer += self._audio_resampler.process(chunk.data, chunk.format.sample_rate)
        async for event in self._run_frames(self._frame_samples, MODEL_RATE):
            yield event

    def _to_mono(self, chunk: AudioChunk) -> AudioChunk:
        # A transport can cut a stereo frame in two, so join the halves before the downmix.
        chunk = self._source_frame_aligner.align(chunk)
        return to_mono_chunk(chunk) if chunk.format.channels > 1 else chunk

    async def _run_frames(self, frame_samples: int, rate: int) -> AsyncIterator[Event]:
        """Run the model on every complete frame of the buffer."""
        import numpy as np

        frame_bytes = frame_samples * 2
        while len(self._buffer) >= frame_bytes:
            frame = np.frombuffer(self._buffer[:frame_bytes], dtype=np.int16)
            self._buffer = self._buffer[frame_bytes:]
            for event in self._detect(frame, self._advance_audio_time(frame_samples, rate)):
                yield event
            # A long chunk holds many frames. Let the rest of the session run in between.
            if len(self._buffer) >= frame_bytes:
                await asyncio.sleep(0)

    # ── Start and stop rules ──────────────────────────────────────

    def _advance_audio_time(self, frame_samples: int, sample_rate: int) -> Fraction:
        """Advance by one frame, and return the position in the audio in seconds."""
        self._audio_time += Fraction(frame_samples, sample_rate)
        return self._audio_time

    def _evaluate_speech(self, speech_prob: float, now: Fraction) -> Iterator[Event]:
        """Yield the event that a speech probability at *now* leads to, if any."""
        if speech_prob >= self._threshold:
            self._silence_start_time = None
            if not self._is_speaking:
                if self._speech_start_time is None:
                    self._speech_start_time = now
                if not self._speech_confirmed and _elapsed_meets(
                    self._speech_start_time, now, self._min_speech_duration_ms
                ):
                    self._is_speaking = True
                    self._speech_confirmed = True
                    yield VADStartSpeaking()
        else:
            self._speech_start_time = None
            self._speech_confirmed = False
            if self._is_speaking:
                if self._silence_start_time is None:
                    self._silence_start_time = now
                if _elapsed_meets(self._silence_start_time, now, self._min_silence_duration_ms):
                    self._is_speaking = False
                    self._silence_start_time = None
                    yield VADStopSpeaking()

    # ── Lifecycle ─────────────────────────────────────────────────

    def reset(self) -> None:
        """Forget the audio so far, and start a new stream."""
        self._is_speaking = False
        self._speech_start_time = None
        self._silence_start_time = None
        self._speech_confirmed = False
        self._audio_time = Fraction(0)
        self._drop_audio()

    def close(self) -> None:
        """Release the model. The next :meth:`process` loads it again."""
        self._model = None
        self._drop_audio()

    def _drop_audio(self) -> None:
        self._audio_resampler.reset()
        self._source_frame_aligner.reset()
        self._buffer = b""
