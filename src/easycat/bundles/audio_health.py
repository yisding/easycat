"""Find audio in a recording that nobody can understand.

- Clipping: the audio of the bot or of the caller is at full volume for a while, which sounds
  distorted.
- A caller who is nearly silent for a whole turn: a muted microphone, or a wrong volume.
- Dead air: a long gap in a turn in which neither of them says anything.

Phone audio (8-bit mu-law) is skipped.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any, Literal

import numpy as np
import numpy.typing as npt

from easycat.bundles.pcm import decode_pcm_mono
from easycat.bundles.turn_timeline import record_wall_ns, reply_audio_ns, safe_turn_id
from easycat.journal.record_fields import record_name
from easycat.journal.records import NO_TURN_ID

Side = Literal["bot", "caller"]
Samples = npt.NDArray[np.int16]

#: Only this many bytes at the start and at the end of an artifact are checked.
AUDIO_ANALYSIS_BYTE_CAP = 64 * 1024

# Anybody can write a recording, so a check reads a limited number of artifacts.
_MAX_ARTIFACTS_PER_SIDE = 512
_MAX_REF_LENGTH = 128

# Full scale is 32767. Some codecs stay just below it.
_CLIP_LEVEL = 32760

_PCM16_ENCODINGS = frozenset({"", "pcm", "pcm16", "pcm_s16le", "linear16"})


class RecordedAudio:
    """The samples of the artifacts in a recording. Each one is read once."""

    def __init__(self, read_artifact: Callable[[str], bytes | None]) -> None:
        self._read_artifact = read_artifact
        self._samples: dict[str, Samples] = {}
        self._artifacts: Counter[Side] = Counter()

    def samples(self, record: Mapping[str, Any]) -> Samples:
        """Return the samples of a record of the bot or the caller, or none for other records."""
        side = _side(record)
        ref = record.get("input_ref" if side == "caller" else "output_ref")
        if side is None or not isinstance(ref, str) or not _is_safe_ref(ref):
            return np.zeros(0, dtype=np.int16)
        if not _is_pcm16(_data(record)):
            return np.zeros(0, dtype=np.int16)
        if ref not in self._samples:
            # The bot has its own limit. A long reply must not use up that of the caller.
            if self._artifacts[side] >= _MAX_ARTIFACTS_PER_SIDE:
                return np.zeros(0, dtype=np.int16)
            self._artifacts[side] += 1
            self._samples[ref] = _head_and_tail(self._read_artifact(ref) or b"")
        return self._samples[ref]


def _data(record: Mapping[str, Any]) -> dict[str, Any]:
    data = record.get("data")
    return data if isinstance(data, dict) else {}


def _side(record: Mapping[str, Any]) -> Side | None:
    name = record_name(record)
    if name == "tts_frame":
        return "bot"
    if name == "stage_start" and _data(record).get("stage") == "stt":
        return "caller"
    return None


def _is_safe_ref(ref: str) -> bool:
    return 0 < len(ref) <= _MAX_REF_LENGTH and "/" not in ref and "\\" not in ref


def _is_pcm16(data: Mapping[str, Any]) -> bool:
    width, encoding = data.get("sample_width"), data.get("encoding")
    return width in (None, 2) and (
        encoding is None
        or (isinstance(encoding, str) and encoding.strip().lower() in _PCM16_ENCODINGS)
    )


def _head_and_tail(pcm: bytes) -> Samples:
    # Without an incomplete sample at its end. The tail would start in the middle of a sample.
    pcm = pcm[: len(pcm) // 2 * 2]
    if len(pcm) > 2 * AUDIO_ANALYSIS_BYTE_CAP:
        pcm = pcm[:AUDIO_ANALYSIS_BYTE_CAP] + pcm[-AUDIO_ANALYSIS_BYTE_CAP:]
    return decode_pcm_mono(pcm, sample_width=2, channels=1)


def longest_clipped_run(samples: Samples) -> int:
    """Return how many samples in a row are at full scale, at most."""
    clipped = np.abs(samples.astype(np.int32)) >= _CLIP_LEVEL
    edges = np.flatnonzero(np.diff(clipped, prepend=False, append=False))
    return int((edges[1::2] - edges[::2]).max(initial=0))


def rms(samples: Samples) -> float:
    """Return the loudness of the samples."""
    return math.sqrt(np.square(samples, dtype=np.float64).mean()) if len(samples) else 0.0


def find_clipping(
    records: list[dict[str, Any]], audio: RecordedAudio, *, clip_consecutive: int
) -> list[tuple[Side, str | None, int | None]]:
    """Return the side, turn and sequence number of each record with clipped audio."""
    hits: list[tuple[Side, str | None, int | None]] = []
    for record in records:
        side = _side(record)
        if side is not None and longest_clipped_run(audio.samples(record)) >= clip_consecutive:
            sequence = record.get("sequence")
            turn_id = safe_turn_id(record.get("turn_id"))
            hits.append((side, turn_id, sequence if isinstance(sequence, int) else None))
    return hits


def find_silent_callers(
    records: list[dict[str, Any]], audio: RecordedAudio, *, silence_rms: float
) -> dict[str, float]:
    """Return the turns in which the caller was never louder than *silence_rms*, and how loud."""
    loudest: dict[str, float] = {}
    for record in records:
        turn_id = safe_turn_id(record.get("turn_id"))
        if turn_id is None or _side(record) != "caller":
            continue
        samples = audio.samples(record)
        if len(samples):
            loudest[turn_id] = max(loudest.get(turn_id, 0.0), rms(samples))
    return {turn_id: level for turn_id, level in loudest.items() if level < silence_rms}


_ACTIVE_AUDIO_NAMES = frozenset({"tts_audio", "tts_frame", "stage_start"})


def find_dead_air(records: list[dict[str, Any]], *, dead_air_ms: float) -> dict[str, float]:
    """Return the turns with a gap of more than *dead_air_ms* without audio, and the longest gap.

    Audio of the bot counts for as long as it takes to play, because TTS delivers it much
    faster than that.
    """
    by_turn: dict[str, list[tuple[int, int]]] = {}
    for record in records:
        name = record_name(record)
        if name not in _ACTIVE_AUDIO_NAMES:
            continue
        if name == "stage_start" and _data(record).get("stage") != "stt":
            continue
        turn_id = safe_turn_id(record.get("turn_id"))
        if turn_id is None or turn_id == NO_TURN_ID:
            continue
        wall = record_wall_ns(record)
        if wall is None:
            continue
        by_turn.setdefault(turn_id, []).append((wall, reply_audio_ns(record)))

    flagged: dict[str, float] = {}
    for turn_id, moments in by_turn.items():
        moments.sort()
        max_gap_ns = 0
        audible_until = moments[0][0]
        for wall, audio_ns in moments:
            max_gap_ns = max(max_gap_ns, wall - audible_until)
            audible_until = max(audible_until, wall) + audio_ns
        gap_ms = max_gap_ns / 1_000_000
        if gap_ms > dead_air_ms:
            flagged[turn_id] = gap_ms
    return flagged
