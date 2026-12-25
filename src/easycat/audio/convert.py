"""Audio processing utilities: resampling, mono downmix, and format conversion."""

from __future__ import annotations

import io
import struct
from dataclasses import replace
from typing import TYPE_CHECKING

from easycat.audio.format import AudioChunk, AudioFormat

if TYPE_CHECKING:
    import numpy as np


def load_resampler() -> None:
    """Import SoXR and NumPy now rather than on the first live audio frame."""
    import numpy  # noqa: F401
    import soxr  # noqa: F401


def _require_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def validate_pcm16_format(name: str, fmt: AudioFormat) -> None:
    """Require PCM16 audio with a positive integer channel count."""
    if fmt.encoding != "pcm" or fmt.sample_width != 2:
        raise ValueError(
            f"{name} must be PCM16 audio "
            f"(got encoding={fmt.encoding!r}, sample_width={fmt.sample_width!r})"
        )
    if isinstance(fmt.channels, bool) or not isinstance(fmt.channels, int) or fmt.channels <= 0:
        raise ValueError(f"{name}.channels must be a positive integer (got {fmt.channels!r})")


def pcm_to_wav(pcm_data: bytes, fmt: AudioFormat) -> bytes:
    """Convert raw PCM16 data to WAV file bytes."""
    buf = io.BytesIO()
    data_size = len(pcm_data)
    bits_per_sample = fmt.sample_width * 8

    buf.write(b"RIFF")
    buf.write(struct.pack("<I", 36 + data_size))
    buf.write(b"WAVE")
    buf.write(b"fmt ")
    buf.write(struct.pack("<I", 16))
    buf.write(struct.pack("<H", 1))  # PCM format
    buf.write(struct.pack("<H", fmt.channels))
    buf.write(struct.pack("<I", fmt.sample_rate))
    buf.write(struct.pack("<I", fmt.bytes_per_second))
    buf.write(struct.pack("<H", fmt.frame_size))
    buf.write(struct.pack("<H", bits_per_sample))
    buf.write(b"data")
    buf.write(struct.pack("<I", data_size))
    buf.write(pcm_data)

    return buf.getvalue()


def resample(data: bytes, from_rate: int, to_rate: int) -> bytes:
    """Resample one complete PCM16 *mono* buffer with SoXR.

    The byte buffer is treated as a single interleaved-free int16 stream,
    so multi-channel input must be downmixed (see :func:`to_mono` /
    :func:`to_mono_chunk`) before calling this; interleaved stereo would be
    resampled as garbage. Use :class:`PCM16StreamResampler` for live audio that
    arrives in chunks.
    """
    from_rate = _require_positive_int("from_rate", from_rate)
    to_rate = _require_positive_int("to_rate", to_rate)
    if from_rate == to_rate:
        return data

    # Drop any odd trailing byte: a 16-bit sample split across a chunk boundary
    # can't be reconstructed within a single call. Callers that stream arbitrary
    # byte-length chunks (TTSBase) buffer the leftover byte so no audio is lost.
    if len(data) % 2:
        data = data[:-1]
    if not data:
        return b""

    import soxr

    return _to_pcm16(soxr.resample(_to_float32(data), from_rate, to_rate))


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
            # Downsampling must remain band-limited; LQ materially reduces the
            # live filter window while still suppressing aliases. Upsampling
            # cannot fold energy into the destination band, so QQ's stateful
            # cubic interpolation avoids adding an 80 ms startup buffer to
            # common telephony 8 -> 16 kHz ingress.
            quality="QQ" if to_rate > from_rate else "LQ",
        )

    def process(self, pcm: bytes, *, final: bool) -> bytes:
        self._received += len(pcm) // 2
        output = self._stream.resample_chunk(_to_float32(pcm), last=final)
        self._output_count += len(output)
        return _to_pcm16(output)

    @property
    def pending_output_bytes(self) -> int:
        # SoXR rounds the final sample count to the nearest sample, with .5
        # rounded up. Track it explicitly: ``delay()`` is fractional for
        # non-integral rate ratios, and ``ceil(delay)`` can over-report a
        # short stream by one sample.
        expected = (2 * self._received * self._to_rate + self._from_rate) // (2 * self._from_rate)
        return max(0, expected - self._output_count) * 2


class PCM16StreamResampler:
    """Low-latency stateful PCM16-mono resampling to one target rate.

    Filter history, interpolation phase, and a split trailing byte survive
    calls. A source-rate change cleanly finishes the old segment before
    starting a fresh one. Call :meth:`finish` at a real stream boundary or
    :meth:`reset` when buffered output must be discarded (for example,
    barge-in cancellation).
    """

    def __init__(self, target_rate: int) -> None:
        self._target_rate = _require_positive_int("target_rate", target_rate)
        self._source_rate: int | None = None
        self._state: _SoxrStream | None = None
        self._byte_carry = b""

    @property
    def target_rate(self) -> int:
        return self._target_rate

    @property
    def source_rate(self) -> int | None:
        return self._source_rate

    @property
    def pending_output_bytes(self) -> int:
        """PCM16 bytes that :meth:`finish` would currently emit."""
        if self._state is None:
            return 0
        return self._state.pending_output_bytes

    def process(self, data: bytes, source_rate: int) -> bytes:
        """Convert the next contiguous PCM16-mono chunk."""
        source_rate = _require_positive_int("source_rate", source_rate)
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
        """Flush interpolation output and reset for the next stream."""
        output = b""
        if self._state is not None:
            output = self._state.process(b"", final=True)
        self.reset()
        return output

    def reset(self) -> None:
        """Discard pending state without emitting it."""
        self._source_rate = None
        self._state = None
        self._byte_carry = b""


def resample_chunk(chunk: AudioChunk, to_rate: int) -> AudioChunk:
    """Resample PCM16 channels independently and restore their interleaving.

    A trailing incomplete frame is discarded, matching :func:`resample`'s
    treatment of an incomplete PCM16 sample without letting bytes from one
    channel shift into another.
    """
    if chunk.format.sample_rate == to_rate:
        return chunk

    fmt = chunk.format
    validate_pcm16_format("chunk.format", fmt)
    channels = fmt.channels
    frame_size = channels * fmt.sample_width
    frame_count = len(chunk.data) // frame_size
    aligned_data = chunk.data[: frame_count * frame_size]

    if channels == 1:
        new_data = resample(aligned_data, fmt.sample_rate, to_rate)
    else:
        total_samples = frame_count * channels
        samples = struct.unpack(f"<{total_samples}h", aligned_data)
        resampled_channels = [
            resample(
                struct.pack(f"<{frame_count}h", *samples[channel_index::channels]),
                fmt.sample_rate,
                to_rate,
            )
            for channel_index in range(channels)
        ]

        output_lengths = {len(channel_data) for channel_data in resampled_channels}
        if len(output_lengths) != 1:
            raise RuntimeError("resampling produced different output lengths across channels")
        channel_bytes = output_lengths.pop() if output_lengths else 0
        output_frames = channel_bytes // fmt.sample_width
        per_channel = [
            struct.unpack(f"<{output_frames}h", channel[: output_frames * fmt.sample_width])
            for channel in resampled_channels
        ]
        new_data = struct.pack(
            f"<{output_frames * channels}h",
            *(sample for frame in zip(*per_channel, strict=True) for sample in frame),
        )

    new_format = AudioFormat(
        sample_rate=to_rate,
        channels=fmt.channels,
        sample_width=fmt.sample_width,
        encoding=fmt.encoding,
    )
    return replace(chunk, data=new_data, format=new_format)


def to_mono(data: bytes, channels: int) -> bytes:
    """Downmix multi-channel PCM16 audio to mono by averaging channels."""
    channels = _require_positive_int("channels", channels)
    if channels == 1:
        return data

    samples_per_frame = channels
    bytes_per_sample = 2
    frame_size = samples_per_frame * bytes_per_sample
    num_frames = len(data) // frame_size

    mono_samples: list[int] = []
    for i in range(num_frames):
        offset = i * frame_size
        frame_samples = struct.unpack(f"<{channels}h", data[offset : offset + frame_size])
        avg = round(sum(frame_samples) / channels)
        mono_samples.append(max(-32768, min(32767, avg)))

    return struct.pack(f"<{len(mono_samples)}h", *mono_samples)


class AudioFrameAligner:
    """Carry incomplete source frames across streaming audio chunks.

    A transport can split interleaved PCM frames at arbitrary byte offsets.
    Downmixing either half independently loses or cross-pairs channel samples,
    so consumers that normalize multi-channel streaming audio must align the
    source geometry first. A format change deliberately drops an incomplete
    old frame rather than combining it with different audio geometry.
    """

    def __init__(self) -> None:
        self._carry = b""
        self._carry_format: AudioFormat | None = None

    def align(self, chunk: AudioChunk) -> AudioChunk:
        """Return ``chunk`` with only complete source frames.

        Any trailing partial frame is retained for the next same-format
        chunk. Call :meth:`reset` at a stream boundary when it must be
        discarded instead.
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
        """Discard an incomplete frame at an explicit stream boundary."""
        self._carry = b""
        self._carry_format = None


def to_mono_chunk(chunk: AudioChunk) -> AudioChunk:
    """Downmix an AudioChunk to mono."""
    if chunk.format.channels == 1:
        return chunk
    new_data = to_mono(chunk.data, chunk.format.channels)
    new_format = AudioFormat(
        sample_rate=chunk.format.sample_rate,
        channels=1,
        sample_width=chunk.format.sample_width,
        encoding=chunk.format.encoding,
    )
    return replace(chunk, data=new_data, format=new_format)
