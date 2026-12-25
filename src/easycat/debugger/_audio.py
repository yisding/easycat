"""The audio that was recorded in one turn."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.bundles.turn_timeline import record_mono_ns
from easycat.debugger._sources import DebuggerSource
from easycat.journal.record_fields import record_sequence
from easycat.journal.records import AEC_REFERENCE_FRAME_NAME

logger = logging.getLogger(__name__)

#: A picture or a check of a turn needs all its audio in memory at once.
MAX_ANALYZED_BYTES = 32 * 1024 * 1024


class AudioError(ValueError):
    """The debugger cannot work on the audio of a turn.

    ``code`` and ``status`` are for the HTTP answer.
    """

    def __init__(self, message: str, *, code: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class _Track:
    """Which records hold the audio of a track, and in which field."""

    record_name: str
    ref_field: str
    stage: str | None = None


TRACKS = {
    # What the bot said.
    "tts": _Track("tts_frame", "output_ref"),
    # What speech-to-text and voice detection heard.
    "mic": _Track("stage_start", "input_ref", stage="stt"),
    "vad": _Track("stage_start", "input_ref", stage="vad"),
    # What the echo canceller got from the microphone and from the bot, and what it returned.
    "raw_mic": _Track("stage_start", "input_ref", stage="audio"),
    "reference": _Track(AEC_REFERENCE_FRAME_NAME, "output_ref"),
    "post_aec": _Track("stage_complete", "output_ref", stage="audio"),
}


@dataclass(frozen=True, slots=True)
class TurnAudio:
    """The frames of one track, in the order in which they were recorded."""

    frames: list[bytes]
    format: AudioFormat
    start_ns: int | None

    @property
    def pcm(self) -> bytes:
        return b"".join(self.frames)


def turn_audio(
    source: DebuggerSource, turn_id: str, track: str, *, max_bytes: int | None = MAX_ANALYZED_BYTES
) -> TurnAudio | None:
    """Return the audio of a track in one turn, or None if there is none.

    A frame of another format than the first one is left out, with a warning in the log. The
    bot's own speech never changes its format, so there it is an error. So is audio of more than
    *max_bytes*.
    """
    spec = TRACKS[track]
    found: list[tuple[int, dict[str, Any], bytes]] = []
    size = 0
    for record in source.records():
        if record.get("turn_id") != turn_id or record.get("name") != spec.record_name:
            continue
        if spec.stage is not None and _data(record).get("stage") != spec.stage:
            continue
        sequence, ref = record_sequence(record), record.get(spec.ref_field)
        pcm = source.artifact(ref) if ref and sequence is not None else None
        if sequence is None or not pcm:
            continue
        size += len(pcm)
        if max_bytes is not None and size > max_bytes:
            raise AudioError(
                f"The {track} audio of this turn is over {max_bytes // 1024**2} MB, "
                "which is too much to check here",
                code="AUDIO_TOO_LARGE",
                status=413,
            )
        found.append((sequence, record, pcm))
    if not found:
        return None

    found.sort(key=lambda frame: frame[0])
    first = found[0][1]
    fmt = recorded_format(_data(first))
    frames = [pcm for _, record, pcm in found if recorded_format(_data(record)) == fmt]
    if left_out := len(found) - len(frames):
        if track == "tts":
            raise AudioError(
                "The speech of the bot in this turn has more than one audio format",
                code="MIXED_AUDIO_FORMATS",
                status=409,
            )
        logger.warning(
            "Left out %d frames of the %s audio in turn %s, which are not in %s",
            left_out,
            track,
            turn_id,
            fmt,
        )
    return TurnAudio(frames, fmt, record_mono_ns(first))


def _data(record: Mapping[str, Any]) -> dict[str, Any]:
    data = record.get("data")
    return data if isinstance(data, dict) else {}


def recorded_format(data: Mapping[str, Any]) -> AudioFormat:
    """Return the format that a record names, or 16 kHz mono PCM16 where it makes no sense.

    Anybody can write a recording. A sample width that the debugger cannot read stays as it is,
    so that the page can say so.
    """
    rate, channels, width = (
        int(value) if isinstance(value, int) else 0
        for value in map(data.get, ("sample_rate", "channels", "sample_width"))
    )
    default = PCM16_MONO_16K
    encoding = data.get("encoding")
    return AudioFormat(
        sample_rate=rate if 8_000 <= rate <= 192_000 else default.sample_rate,
        channels=channels if channels in (1, 2) else default.channels,
        sample_width=width if width > 0 else default.sample_width,
        encoding=encoding if isinstance(encoding, str) else default.encoding,
    )
