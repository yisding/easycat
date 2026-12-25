"""Audio processing utilities: resampling, mono downmix, and format conversion."""

from __future__ import annotations

import io
import wave
from dataclasses import replace
from typing import TYPE_CHECKING

from easycat._internal.numeric import require_positive_int
from easycat.audio.format import AudioChunk, AudioFormat

if TYPE_CHECKING:
    import numpy as np


def load_resampler() -> None:
    """Import SoXR and NumPy now rather than on the first live audio frame."""
    import numpy  # noqa: F401
    import soxr  # noqa: F401


def validate_pcm16_format(name: str, fmt: AudioFormat) -> None:
    """Raise ``ValueError`` unless *fmt* is PCM16."""
    if fmt.encoding != "pcm" or fmt.sample_width != 2:
        raise ValueError(
            f"{name} must be PCM16 audio "
            f"(got encoding={fmt.encoding!r}, sample_width={fmt.sample_width!r})"
        )


def pcm_to_wav(pcm_data: bytes, fmt: AudioFormat) -> bytes:
    """Return a WAV file with raw PCM data."""
    wav = io.BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setnchannels(fmt.channels)
        writer.setsampwidth(fmt.sample_width)
        writer.setframerate(fmt.sample_rate)
        writer.writeframes(pcm_data)
    return wav.getvalue()


def resample(data: bytes, from_rate: int, to_rate: int, *, channels: int = 1) -> bytes:
    """Resample one complete PCM16 buffer. An incomplete frame at its end is dropped.

    Live audio arrives in chunks, and they need :class:`PCM16StreamResampler`.
    """
    require_positive_int("from_rate", from_rate)
    require_positive_int("to_rate", to_rate)
    require_positive_int("channels", channels)
    if from_rate == to_rate:
        return data
    data = data[: len(data) - len(data) % (channels * 2)]
    if not data:
        return b""

    import soxr

    return _to_pcm16(soxr.resample(_to_float32(data).reshape(-1, channels), from_rate, to_rate))


def _to_float32(pcm: bytes) -> np.ndarray:
    import numpy as np

    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def _to_pcm16(samples: np.ndarray) -> bytes:
    """Round to the nearest sample; truncating would bias the signal toward zero."""
    import numpy as np

    return np.clip(np.rint(samples * 32768.0), -32768, 32767).astype("<i2").tobytes()


class _SoxrStream:
    """SoXR streaming state for one fixed rate pair."""

    def __init__(self, from_rate: int, to_rate: int) -> None:
        import soxr

        self._from_rate = from_rate
        self._to_rate = to_rate
        self._received = 0
        self._output_count = 0
        self._stream = soxr.ResampleStream(
            from_rate,
            to_rate,
            1,
            dtype="float32",
            # A lower rate needs a filter against aliases, and LQ is the one that holds
            # back the least audio. A higher rate has no aliases, so QQ does without one,
            # which saves 80 ms at the start of a phone call (8 to 16 kHz).
            quality="QQ" if to_rate > from_rate else "LQ",
        )

    def process(self, pcm: bytes, *, final: bool) -> bytes:
        self._received += len(pcm) // 2
        output = self._stream.resample_chunk(_to_float32(pcm), last=final)
        self._output_count += len(output)
        return _to_pcm16(output)

    @property
    def pending_output_bytes(self) -> int:
        # SoXR rounds the final sample count to the nearest sample, and .5 up. Its own
        # ``delay()`` is a fraction for some rates, and can be one sample too high.
        expected = (2 * self._received * self._to_rate + self._from_rate) // (2 * self._from_rate)
        return max(0, expected - self._output_count) * 2


class PCM16StreamResampler:
    """Resample live PCM16 mono audio, chunk by chunk, to one target rate.

    The filter and half of a split sample carry over from call to call, so a little audio is
    always held back. Call :meth:`finish` at the end of a stream to get it, or :meth:`reset`
    to drop it. When the source rate changes, the old audio is finished first.
    """

    def __init__(self, target_rate: int) -> None:
        require_positive_int("target_rate", target_rate)
        self._target_rate = target_rate
        self._source_rate: int | None = None
        self._state: _SoxrStream | None = None
        self._byte_carry = b""

    @property
    def pending_output_bytes(self) -> int:
        """PCM16 bytes that :meth:`finish` would currently emit."""
        if self._state is None:
            return 0
        return self._state.pending_output_bytes

    def process(self, data: bytes, source_rate: int) -> bytes:
        """Convert the next contiguous PCM16-mono chunk."""
        require_positive_int("source_rate", source_rate)
        prefix = b""
        if self._source_rate is not None and source_rate != self._source_rate:
            prefix = self.finish()
        if self._source_rate is None:
            self._source_rate = source_rate
            if source_rate != self._target_rate:
                self._state = _SoxrStream(source_rate, self._target_rate)

        aligned = self._byte_carry + data
        if len(aligned) % 2:
            self._byte_carry = aligned[-1:]
            aligned = aligned[:-1]
        else:
            self._byte_carry = b""
        if not aligned:
            return prefix
        if source_rate == self._target_rate:
            return prefix + aligned

        assert self._state is not None
        return prefix + self._state.process(aligned, final=False)

    def finish(self) -> bytes:
        """Return the audio that was held back, and start over."""
        output = b""
        if self._state is not None:
            output = self._state.process(b"", final=True)
        self.reset()
        return output

    def reset(self) -> None:
        """Drop the audio that was held back, and start over."""
        self._source_rate = None
        self._state = None
        self._byte_carry = b""


def resample_chunk(chunk: AudioChunk, to_rate: int) -> AudioChunk:
    """Resample a complete PCM16 chunk. An incomplete frame at its end is dropped."""
    fmt = chunk.format
    if fmt.sample_rate == to_rate:
        return chunk
    validate_pcm16_format("chunk.format", fmt)
    data = resample(chunk.data, fmt.sample_rate, to_rate, channels=fmt.channels)
    return replace(chunk, data=data, format=replace(fmt, sample_rate=to_rate))


def to_mono(data: bytes, channels: int) -> bytes:
    """Downmix interleaved PCM16 to mono by averaging the channels."""
    require_positive_int("channels", channels)
    if channels == 1:
        return data

    import numpy as np

    complete = len(data) - len(data) % (channels * 2)
    frames = np.frombuffer(data[:complete], dtype="<i2").reshape(-1, channels)
    return np.rint(frames.mean(axis=1)).astype("<i2").tobytes()


class AudioFrameAligner:
    """Hold back a frame that a transport cut in two until its other half comes in.

    Without this, a downmix would mix the left and right channels of different samples.
    """

    def __init__(self) -> None:
        self._carry = b""
        self._carry_format: AudioFormat | None = None

    def align(self, chunk: AudioChunk) -> AudioChunk:
        """Return the complete frames, with what was left over from the chunk before.

        Leftovers of another format are dropped.
        """
        if self._carry_format != chunk.format:
            self.reset()

        data = self._carry + chunk.data
        remainder = len(data) % chunk.format.frame_size
        if remainder:
            self._carry = data[-remainder:]
            self._carry_format = chunk.format
            data = data[:-remainder]
        else:
            self.reset()
        return replace(chunk, data=data)

    def reset(self) -> None:
        """Drop the incomplete frame."""
        self._carry = b""
        self._carry_format = None


def to_mono_chunk(chunk: AudioChunk) -> AudioChunk:
    """Downmix an AudioChunk to mono."""
    channels = chunk.format.channels
    if channels == 1:
        return chunk
    return replace(
        chunk, data=to_mono(chunk.data, channels), format=replace(chunk.format, channels=1)
    )
