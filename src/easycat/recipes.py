"""Two short cuts for scripts: write down a WAV file, and speak one sentence.

A bot that talks with people is a :class:`easycat.VoiceApp`.
"""

from __future__ import annotations

import wave
from pathlib import Path
from typing import TYPE_CHECKING

from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import STTEventType, TTSEventType
from easycat.providers import close_if_supported
from easycat.stt.factory import create_stt
from easycat.transports.pacing import TransportPacer
from easycat.tts.factory import create_tts
from easycat.tts.input import TTSInput

if TYPE_CHECKING:
    from easycat.providers import Transport

__all__ = ["speak", "transcribe_file"]


async def transcribe_file(path: str | Path, *, stt: object = "openai") -> str:
    """Return what is said in a 16-bit PCM WAV file.

    ``stt`` is anything that :func:`easycat.stt.create_stt` takes. A provider that you built
    yourself stays open.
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
    """Say *text* through a transport that is connected.

    ``tts`` is anything that :func:`easycat.tts.create_tts` takes. A provider that you built
    yourself stays open.

    Returns how many pieces of audio the transport took, and how many it refused.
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
