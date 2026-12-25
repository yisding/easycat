"""Shape rendered DTMF tones for a transport's outbound audio format."""

from __future__ import annotations

import array
import asyncio

from easycat.audio.convert import resample
from easycat.audio.format import PCM16_MONO_8K, AudioChunk, AudioFormat
from easycat.session._audio_router import DTMF_TONE_CHUNK_ATTR

# In-band DTMF frames are 20 ms long (Twilio's media frame size).
_DTMF_FRAMES_PER_SECOND = 50
# Bursts longer than this are resampled off the event loop.
_DTMF_OFFLOAD_RESAMPLE_BYTES = 5 * PCM16_MONO_8K.bytes_per_second


def dtmf_output_format(transport: object) -> AudioFormat:
    """Return the PCM16 format to send in-band DTMF tones in on *transport*.

    Not every transport honors ``chunk.format`` (``LocalTransport`` plays
    every frame at its own device rate), so tones are rendered in the
    transport's preferred TTS output format, else its ``audio_format``, the
    same contract TTS output is aligned to. Transports that expose neither get
    8 kHz mono, the native DTMF rendering rate.
    """
    for attr in ("preferred_tts_output_format", "audio_format"):
        fmt = getattr(transport, attr, None)
        if isinstance(fmt, AudioFormat) and fmt.encoding == "pcm" and fmt.sample_width == 2:
            return fmt
    return PCM16_MONO_8K


def _convert_dtmf_pcm(pcm: bytes, target: AudioFormat) -> bytes:
    """Convert 8 kHz mono PCM16 tones to *target*'s rate and channel count."""
    data = resample(pcm, PCM16_MONO_8K.sample_rate, target.sample_rate)
    if target.channels == 1:
        return data
    mono = array.array("h")
    mono.frombytes(data)
    interleaved = array.array("h", bytes(len(data) * target.channels))
    for channel in range(target.channels):
        interleaved[channel :: target.channels] = mono
    return interleaved.tobytes()


async def convert_dtmf_pcm(pcm: bytes, target: AudioFormat) -> bytes:
    """Convert rendered tones to *target*, leaving the event loop for long bursts."""
    if target == PCM16_MONO_8K:
        return pcm
    if len(pcm) > _DTMF_OFFLOAD_RESAMPLE_BYTES:
        return await asyncio.to_thread(_convert_dtmf_pcm, pcm, target)
    return _convert_dtmf_pcm(pcm, target)


def dtmf_tone_chunks(pcm: bytes, target: AudioFormat) -> list[AudioChunk]:
    """Split *pcm* into transport frames marked as protected DTMF audio."""
    frame_bytes = (target.sample_rate // _DTMF_FRAMES_PER_SECOND) * target.frame_size
    chunks: list[AudioChunk] = []
    for offset in range(0, len(pcm), frame_bytes):
        chunk = AudioChunk(data=pcm[offset : offset + frame_bytes], format=target)
        setattr(chunk, DTMF_TONE_CHUNK_ATTR, True)
        chunks.append(chunk)
    return chunks
