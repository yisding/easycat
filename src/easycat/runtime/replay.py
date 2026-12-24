"""Read a recorded bundle back in order, with the audio it saved.

Replay runs nothing: no provider, model, or tool is called.  :func:`replay_frames`
walks the journal records of a bundle and attaches the artifact blobs they refer
to.  :func:`replay_audio` and :func:`replay_stt_audio` return the speech the
session synthesized and the audio it sent to speech recognition.
"""

from __future__ import annotations

import math
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from easycat.debug._turn_timeline import safe_turn_id
from easycat.runtime._record_fields import record_sequence

if TYPE_CHECKING:
    from easycat.debug.bundle import RunBundle


class ReplayError(RuntimeError):
    """A recording refers to audio that its bundle does not contain."""

    def __init__(self, message: str, *, requested_sequence: int, stage: str) -> None:
        super().__init__(message)
        self.requested_sequence = requested_sequence
        self.stage = stage


# ── Records ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReplayFrame:
    """One journal record with the artifact blobs it refers to."""

    sequence: int
    stage: str
    kind: str
    name: str
    turn_id: str | None
    data: dict[str, Any]
    input_blob: bytes | None = None
    output_blob: bytes | None = None
    input_ref: str | None = None
    output_ref: str | None = None
    error: dict[str, Any] | None = None


STAGE_NAMES: frozenset[str] = frozenset(
    {"stt", "tts", "vad", "agent", "audio", "transport", "telephony", "turn"}
)


def replay_frames(
    bundle: RunBundle,
    *,
    from_sequence: int | None = None,
    to_sequence: int | None = None,
    stages: Collection[str] | None = None,
) -> list[ReplayFrame]:
    """Return the records of *bundle* in recorded order.

    ``from_sequence`` and ``to_sequence`` are inclusive.  ``stages`` keeps only
    records of the named stages; empty or ``None`` keeps every record.  A record
    without a valid sequence has no place in the order and is left out.
    """
    blobs = bundle.artifact_blobs
    frames: list[ReplayFrame] = []
    for record in bundle.records():
        sequence = record_sequence(record)
        if sequence is None:
            continue
        if from_sequence is not None and sequence < from_sequence:
            continue
        if to_sequence is not None and sequence > to_sequence:
            continue
        stage = _record_stage(record)
        if stages and stage not in stages:
            continue
        input_ref = record.get("input_ref")
        output_ref = record.get("output_ref")
        error = record.get("error")
        frames.append(
            ReplayFrame(
                sequence=sequence,
                stage=stage,
                kind=str(record.get("kind") or ""),
                name=record.get("name") or "",
                turn_id=safe_turn_id(record.get("turn_id")),
                data=record.get("data") or {},
                input_blob=blobs.get(input_ref) if input_ref else None,
                output_blob=blobs.get(output_ref) if output_ref else None,
                input_ref=input_ref,
                output_ref=output_ref,
                error=error if isinstance(error, dict) else None,
            )
        )
    return frames


def _record_stage(record: dict[str, Any]) -> str:
    """Return the stage that wrote or observed *record*, or ``""`` for neither."""
    data = record.get("data")
    if isinstance(data, dict):
        for key in ("stage", "observed_stage"):
            stage = data.get(key)
            if isinstance(stage, str) and stage:
                return stage
    return ""


# ── Audio ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReplayAudioChunk:
    """One recorded audio chunk and its PCM format."""

    sequence: int
    data: bytes
    sample_rate: int
    channels: int
    sample_width: int
    encoding: str
    duration_ms: float
    turn_id: str | None


def replay_audio(bundle: RunBundle, *, turn_id: str | None = None) -> list[ReplayAudioChunk]:
    """Return the speech the TTS provider produced, in recorded order.

    Speech that an interruption cut off before the caller heard it is included.
    Joining ``chunk.data`` gives the exact bytes of the recording.  ``turn_id``
    narrows the result to one turn.  Only ``debug="full"`` records audio, so the
    result is empty for other recordings.  Raises :class:`ReplayError` when a
    record refers to audio the bundle does not contain.
    """
    return _recorded_audio(
        bundle, stage="tts", record_name="tts_frame", ref_key="output_ref", turn_id=turn_id
    )


def replay_stt_audio(bundle: RunBundle, *, turn_id: str | None = None) -> list[ReplayAudioChunk]:
    """Return the audio the session sent to speech recognition, in recorded order.

    Works like :func:`replay_audio`.  These records carry no duration, so
    ``duration_ms`` is zero.
    """
    return _recorded_audio(
        bundle, stage="stt", record_name="stage_start", ref_key="input_ref", turn_id=turn_id
    )


def _recorded_audio(
    bundle: RunBundle, *, stage: str, record_name: str, ref_key: str, turn_id: str | None
) -> list[ReplayAudioChunk]:
    chunks: list[ReplayAudioChunk] = []
    for record in bundle.records():
        if record.get("name") != record_name:
            continue
        data = record.get("data")
        if not isinstance(data, dict):
            continue
        if stage not in (data.get("stage"), data.get("observed_stage")):
            continue
        if turn_id is not None and record.get("turn_id") != turn_id:
            continue
        ref = record.get(ref_key)
        if not ref:
            continue
        sequence = int(record.get("sequence") or 0)
        blob = bundle.artifact_blobs.get(ref)
        if blob is None:
            raise ReplayError(
                f"{record_name} {ref_key} {ref!r} at sequence {sequence} "
                "is missing from bundle artifacts",
                requested_sequence=sequence,
                stage=stage,
            )
        chunks.append(
            ReplayAudioChunk(
                sequence=sequence,
                data=blob,
                sample_rate=int(_number(data, "sample_rate")),
                channels=int(_number(data, "channels")),
                sample_width=int(_number(data, "sample_width")),
                encoding=str(data.get("encoding") or ""),
                duration_ms=_number(data, "duration_ms"),
                turn_id=record.get("turn_id"),
            )
        )
    return chunks


def _number(data: dict[str, Any], key: str) -> float:
    """Read a number a bundle may have mangled; anything unusable reads as zero."""
    value = data.get(key)
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0
