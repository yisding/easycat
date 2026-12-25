"""Base class for TTS providers with shared logic."""

from __future__ import annotations

import logging
import struct
from collections.abc import AsyncIterator

from easycat.audio.convert import PCM16StreamResampler, to_mono, validate_pcm16_format
from easycat.audio.format import PCM16_MONO_24K, AudioChunk, AudioFormat
from easycat.events import TTSEvent, TTSEventType
from easycat.tts.input import TTSInput, TTSInputPolicy

logger = logging.getLogger(__name__)


class _AudioConversionState:
    """Frame-alignment and resampling state for one streaming audio source."""

    def __init__(self, output_sample_rate: int) -> None:
        self.sample_carry = b""
        self.sample_carry_format: AudioFormat | None = None
        self.resampler = PCM16StreamResampler(output_sample_rate)

    def reset(self) -> None:
        self.sample_carry = b""
        self.sample_carry_format = None
        self.resampler.reset()


class TTSBase:
    """Start here to write a TTS provider.

    It turns audio of the provider into the format that the session wants, and knows whether
    the utterance is active or cancelled. A subclass adds ``synthesize``.
    """

    def __init__(self, output_format: AudioFormat = PCM16_MONO_24K) -> None:
        self._validate_pcm16_format("output_format", output_format)
        self._output_format = output_format
        self._cancelled = False
        self._active = False
        self._default_audio_state = self._new_audio_conversion_state()

    def _new_audio_conversion_state(self) -> _AudioConversionState:
        """Create isolated alignment state for one provider stream/context."""
        return _AudioConversionState(self._output_format.sample_rate)

    def _audio_state(self, state: _AudioConversionState | None) -> _AudioConversionState:
        return self._default_audio_state if state is None else state

    def _reset_audio_state(self, state: _AudioConversionState | None = None) -> None:
        """Forget half a sample and delayed audio, before an utterance starts or starts again.

        Half a sample of a lost connection would shift every sample of the new one.
        """
        self._audio_state(state).reset()

    @staticmethod
    def _validate_pcm16_format(name: str, fmt: AudioFormat) -> None:
        validate_pcm16_format(name, fmt)

    def _upmix_to_output_channels(self, data: bytes) -> bytes:
        channels = self._output_format.channels
        if channels == 1 or not data:
            return data
        sample_count = len(data) // 2
        samples = struct.unpack(f"<{sample_count}h", data)
        interleaved = tuple(sample for sample in samples for _ in range(channels))
        return struct.pack(f"<{len(interleaved)}h", *interleaved)

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled

    @property
    def is_active(self) -> bool:
        return self._active

    def _start_synthesis(self) -> None:
        """Mark synthesis as active and reset cancellation state."""
        self._cancelled = False
        self._active = True
        self._reset_audio_state()

    def _end_synthesis(self) -> None:
        """Mark the end of an utterance. Half a sample that is left over is dropped, not played."""
        self._reset_audio_state()
        self._active = False

    def _make_audio_event(
        self,
        data: bytes,
        fmt: AudioFormat | None = None,
        *,
        state: _AudioConversionState | None = None,
    ) -> TTSEvent | None:
        """Return an event with the audio in the output format, or None when there is none yet.

        A message can end in the middle of a sample. The rest waits for the next call.
        """
        source_format = fmt if fmt is not None else self._output_format
        self._validate_pcm16_format("source_format", source_format)
        audio_state = self._audio_state(state)
        if audio_state.sample_carry_format != source_format:
            audio_state.sample_carry = b""
            audio_state.sample_carry_format = None

        frame_size = source_format.frame_size
        if frame_size > 1:
            data = audio_state.sample_carry + data
            remainder = len(data) % frame_size
            if remainder:
                audio_state.sample_carry = data[-remainder:]
                audio_state.sample_carry_format = source_format
                data = data[:-remainder]
            else:
                audio_state.sample_carry = b""
                audio_state.sample_carry_format = None
        data = self._normalize_audio(data, source_format, state=audio_state)
        # A resampler can hold the first samples back. An empty event would count as first audio.
        if not data:
            return None
        chunk = AudioChunk(data=data, format=self._output_format)
        return TTSEvent(type=TTSEventType.AUDIO, audio=chunk)

    def _finish_audio_event(
        self,
        *,
        emit: bool = True,
        state: _AudioConversionState | None = None,
    ) -> TTSEvent | None:
        """Return the audio that the resampler still holds, or None after a cancellation."""
        audio_state = self._audio_state(state)
        audio_state.sample_carry = b""
        audio_state.sample_carry_format = None
        if not emit or self._cancelled:
            audio_state.resampler.reset()
            return None
        data = self._upmix_to_output_channels(audio_state.resampler.finish())
        if not data:
            return None
        chunk = AudioChunk(data=data, format=self._output_format)
        return TTSEvent(type=TTSEventType.AUDIO, audio=chunk)

    def _make_markers_event(self, markers: list[dict]) -> TTSEvent:
        """Pass the timestamps of the provider on as they are (see ``TTSMarkers``)."""
        return TTSEvent(type=TTSEventType.MARKERS, markers=markers)

    def _normalize_audio(
        self,
        data: bytes,
        source_format: AudioFormat,
        *,
        state: _AudioConversionState | None = None,
    ) -> bytes:
        """Convert whole PCM16 frames to the output format."""
        self._validate_pcm16_format("source_format", source_format)
        audio_state = self._audio_state(state)
        if source_format == self._output_format:
            # After audio in another format, its last samples come first.
            return self._upmix_to_output_channels(audio_state.resampler.finish()) + data

        if source_format.channels > 1:
            data = to_mono(data, source_format.channels)

        # Also for audio at the same rate, so that the last samples of another rate come first.
        data = audio_state.resampler.process(data, source_format.sample_rate)

        return self._upmix_to_output_channels(data)

    @property
    def input_policy(self) -> TTSInputPolicy:
        """Typed input contract for payloads delivered to ``synthesize``."""
        return TTSInputPolicy.plain_text()

    def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        """Yield the audio of *payload* as events.

        ``payload.text`` is plain text, unless :attr:`input_policy` says that the provider
        takes SSML.
        """
        raise NotImplementedError

    async def stop(self) -> None:
        """Gracefully stop the current synthesis."""
        self._active = False

    async def cancel(self) -> None:
        """Immediately cancel synthesis and discard pending output."""
        self._cancelled = True
        self._active = False
