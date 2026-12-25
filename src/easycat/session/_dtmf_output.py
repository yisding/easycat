"""Play DTMF key presses as tones in the audio, in the format the transport sends."""

from __future__ import annotations

import array
import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from easycat._internal.numeric import is_finite_number
from easycat.audio.convert import resample
from easycat.audio.dtmf_tones import (
    DTMFPlaybackCancelled,
    DTMFToneConfig,
    DTMFTonePlayback,
    count_dtmf_keys,
    dtmf_sequence_duration_ms,
    render_dtmf_pcm16_async,
)
from easycat.audio.format import PCM16_MONO_8K, AudioChunk, AudioFormat
from easycat.session._audio_router import DTMF_TONE_CHUNK_ATTR

if TYPE_CHECKING:
    from easycat.session._session import Session

# In-band DTMF frames are 20 ms long (Twilio's media frame size).
_DTMF_FRAMES_PER_SECOND = 50
# Bursts longer than this are resampled off the event loop.
_DTMF_OFFLOAD_RESAMPLE_BYTES = 5 * PCM16_MONO_8K.bytes_per_second


async def play_tones(
    session: Session,
    digits: str,
    *,
    inter_digit_delay_ms: int,
    tone_config: DTMFToneConfig | None,
    fence_timeout_s: float,
    should_continue: Callable[[], bool] | None,
) -> DTMFTonePlayback:
    """Carry out :meth:`Session.play_dtmf_tones`."""
    router = session._audio_router
    _raise_unless_audio_can_play(session)
    router.reject_reentrant_protected_sequence()
    if not is_finite_number(fence_timeout_s) or fence_timeout_s <= 0:
        raise ValueError("fence_timeout_s must be a positive finite number")
    # Before rendering yields: a stream replaced meanwhile calls the burst off.
    bound_stream = router.protected_playback_stream()
    pcm = await render_dtmf_pcm16_async(
        digits,
        inter_digit_delay_ms=inter_digit_delay_ms,
        config=tone_config,
    )
    duration_ms = dtmf_sequence_duration_ms(
        digits,
        inter_digit_delay_ms=inter_digit_delay_ms,
        config=tone_config,
    )
    target = dtmf_output_format(session.transport)
    pcm = await convert_dtmf_pcm(pcm, target)
    # Again: a stop can have begun during the rendering.
    _raise_unless_audio_can_play(session)
    if should_continue is not None and not should_continue():
        raise DTMFPlaybackCancelled("In-band DTMF burst cancelled before any tone was sent")
    return await router.send_protected_sequence(
        dtmf_tone_chunks(pcm, target),
        key_count=count_dtmf_keys(digits),
        duration_ms=duration_ms,
        fence_timeout_s=float(fence_timeout_s),
        should_continue=should_continue,
        bound_stream=bound_stream,
    )


def _raise_unless_audio_can_play(session: Session) -> None:
    if session._runtime_mode == "text_session":
        raise RuntimeError(
            "play_dtmf_tones() needs a session with audio, and this one is text only"
        )
    session._raise_if_stopped()
    if not session._is_running:
        raise RuntimeError("Session is not running; call start() before play_dtmf_tones()")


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
