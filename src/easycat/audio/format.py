"""Audio format types and constants for EasyCat's internal audio contract."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from easycat.session._turn_context import TurnContext


@dataclass(frozen=True)
class AudioFormat:
    """Describes a raw audio encoding."""

    sample_rate: int
    channels: int
    sample_width: int  # bytes per sample (2 = 16-bit)
    encoding: str = "pcm"

    def __post_init__(self) -> None:
        for name in ("sample_rate", "channels", "sample_width"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")

    @property
    def frame_size(self) -> int:
        """Bytes per frame (one sample across all channels)."""
        return self.channels * self.sample_width

    @property
    def bytes_per_second(self) -> int:
        return self.sample_rate * self.frame_size


# Standard format constants
PCM16_MONO_8K = AudioFormat(sample_rate=8000, channels=1, sample_width=2)
PCM16_MONO_16K = AudioFormat(sample_rate=16000, channels=1, sample_width=2)
PCM16_MONO_24K = AudioFormat(sample_rate=24000, channels=1, sample_width=2)
PCM16_MONO_48K = AudioFormat(sample_rate=48000, channels=1, sample_width=2)


@dataclass
class AudioChunk:
    """A chunk of raw audio with format metadata.

    The ``_easycat_*`` fields are for the session only. Its audio router fills them in when a
    chunk goes out, so that a transport that reports later what it played can say which
    session and turn the audio belongs to. Two chunks with the same audio are equal whatever
    these fields hold.
    """

    data: bytes
    format: AudioFormat
    timestamp: float = field(default_factory=time.monotonic)
    _easycat_replay_chunk: bool = field(default=False, repr=False, compare=False)
    _easycat_session_id: str | None = field(default=None, repr=False, compare=False)
    _easycat_turn_id: str | None = field(default=None, repr=False, compare=False)
    _easycat_turn_ref: TurnContext | None = field(default=None, repr=False, compare=False)
    _easycat_capture_allowed: bool | None = field(default=None, repr=False, compare=False)
    # A key tone, which does not count as audio of the turn and is masked in a recording.
    _easycat_dtmf_tone: bool = field(default=False, repr=False, compare=False)
    # The last frame of a series of key tones. A transport that waits for more audio before
    # it starts to play can start now.
    _easycat_dtmf_burst_end: bool = field(default=False, repr=False, compare=False)

    @property
    def num_samples(self) -> int:
        """Number of samples in this chunk (per channel)."""
        return len(self.data) // self.format.frame_size

    @property
    def duration_ms(self) -> float:
        """Duration of this chunk in milliseconds."""
        return (self.num_samples / self.format.sample_rate) * 1000
