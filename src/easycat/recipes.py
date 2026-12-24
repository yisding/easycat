"""Minimal one-call helpers for teaching examples and quick one-offs.

These helpers intentionally wrap only the most common teaching-chapter
cases (``batch transcribe a WAV``, ``speak a string through a transport``)
so example code can stay at 5 lines instead of 25. For production use,
reach for :func:`easycat.create_stt` / :func:`easycat.create_tts` /
:func:`easycat.create_session`.
"""

from __future__ import annotations

import wave
from pathlib import Path
from typing import TYPE_CHECKING

from easycat._transport_pacing import TransportPacer
from easycat.audio_format import AudioChunk, AudioFormat
from easycat.events import STTEventType, TTSEventType
from easycat.runtime.capabilities import close_if_supported
from easycat.stt.factory import create_stt
from easycat.tts.factory import create_tts
from easycat.tts.input import TTSInput

if TYPE_CHECKING:
    from easycat.providers import Transport

__all__ = ["speak", "transcribe_file"]


async def transcribe_file(path: str | Path, *, stt: object = "openai") -> str:
    """Transcribe a 16-bit PCM WAV file and return the final transcript.

    ``stt`` is anything :func:`easycat.create_stt` takes: a provider name, a
    config, or a built provider. A provider that this helper builds is closed
    before it returns; one that you pass in stays open, so you can reuse it.

    Streams the file through the provider in one segment and joins every
    ``FINAL`` event's text with spaces. Raises ``ValueError`` if the file is
    not 16-bit PCM.
    """
    provider = create_stt(stt)
    try:
        with wave.open(str(Path(path)), "rb") as wf:
            if wf.getsampwidth() != 2:
                raise ValueError("transcribe_file expects a 16-bit PCM WAV file")
            audio_format = AudioFormat(
                sample_rate=wf.getframerate(),
                channels=wf.getnchannels(),
                sample_width=2,
            )
            pcm_bytes = wf.readframes(wf.getnframes())

        await provider.start_stream()
        try:
            chunk_size = max(audio_format.bytes_per_second // 10, audio_format.frame_size)
            for i in range(0, len(pcm_bytes), chunk_size):
                await provider.send_audio(
                    AudioChunk(data=pcm_bytes[i : i + chunk_size], format=audio_format)
                )
        finally:
            await provider.end_stream()

        parts: list[str] = []
        async for event in provider.events():
            if event.type == STTEventType.FINAL:
                parts.append(event.text)
        return " ".join(p for p in parts if p).strip()
    finally:
        if provider is not stt:
            await close_if_supported(provider)


async def speak(transport: Transport, text: str, *, tts: object = "openai") -> tuple[int, int]:
    """Synthesize *text* via TTS and stream audio chunks to *transport*.

    The transport must already be connected. ``tts`` is anything
    :func:`easycat.create_tts` takes: a provider name, a config, or a built
    provider. A provider that this helper builds is closed before it returns;
    one that you pass in stays open, so you can reuse it.

    Returns ``(accepted_chunks, rejected_chunks)`` from the transport's
    ``send_audio`` results. Acceptance means scheduled for delivery, not
    confirmed speaker playback.
    """
    provider = create_tts(tts)
    accepted_chunks = rejected_chunks = 0
    pacer = TransportPacer()
    try:
        async for event in provider.synthesize(TTSInput(text=text)):
            if event.type == TTSEventType.AUDIO and event.audio is not None:
                await pacer.wait_for_room(transport)
                delivered = await transport.send_audio(event.audio)
                if delivered is None or bool(delivered):
                    accepted_chunks += 1
                else:
                    rejected_chunks += 1
        return accepted_chunks, rejected_chunks
    finally:
        if provider is not tts:
            await close_if_supported(provider)
