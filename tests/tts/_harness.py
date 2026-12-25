"""What the tests of several text-to-speech providers share."""

from __future__ import annotations

from easycat.audio.format import AudioChunk
from easycat.events import TTSEvent, TTSEventType


def extract_audio_chunks(events: list[TTSEvent]) -> list[AudioChunk]:
    return [event.audio for event in events if event.type == TTSEventType.AUDIO and event.audio]


def verify_pcm16_audio(chunks: list[AudioChunk]) -> bool:
    """Whether there is audio, and all of it is mono PCM16 in whole samples."""
    return bool(chunks) and all(
        (chunk.format.encoding, chunk.format.sample_width, chunk.format.channels) == ("pcm", 2, 1)
        and len(chunk.data) % 2 == 0
        for chunk in chunks
    )
