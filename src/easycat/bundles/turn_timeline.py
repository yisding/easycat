"""When things happened in a turn, read from its journal records.

The debugger and the ``easycat`` commands share these functions. They take plain record
dicts, so they work for a saved bundle, a crash dump and a live session.

- :func:`summarise_turns` counts the records, stages and errors of each turn.
- :func:`build_timeline` gives the time each stage of a turn took.
- :func:`turn_waterfall` adds the milestones: how long each step from the end of the
  caller's sentence to the first sound of the answer took.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from easycat._internal.numeric import is_finite_number
from easycat.journal.record_fields import record_name
from easycat.journal.records import (
    AGENT_DELTA_RECORD_NAME,
    AGENT_FINAL_RECORD_NAME,
    AGENT_REQUEST_STARTED_RECORD_NAME,
    BOT_STARTED_SPEAKING_RECORD_NAME,
    BOT_STOPPED_SPEAKING_RECORD_NAME,
    INTERRUPTION_RECORD_NAME,
    NO_TURN_ID,
    PLAYBACK_MARK_ACK_RECORD_NAME,
    STAGE_COMPLETE_RECORD_NAME,
    STAGE_START_RECORD_NAME,
    STT_FINAL_RECORD_NAME,
    TTS_FRAME_RECORD_NAME,
    VAD_START_SPEAKING_RECORD_NAME,
)

STAGE_ORDER = ("transport", "audio", "vad", "stt", "agent", "tts", "turn", "telephony")

# The records that mark a moment on the way from the caller's sentence to the answer.
_MOMENTS = {
    "vad_stop_speaking": "vad_endpoint",
    STT_FINAL_RECORD_NAME: "stt_final",
    AGENT_REQUEST_STARTED_RECORD_NAME: "agent_request",
    AGENT_DELTA_RECORD_NAME: "agent_first",
    AGENT_FINAL_RECORD_NAME: "agent_first",
    TTS_FRAME_RECORD_NAME: "tts_first",
    "tts_audio": "tts_first",
}

# Each milestone is the time between two moments of a turn. The agent request splits what
# EasyCat waited (``stt_final_to_agent_request_ms``) from what the model took.
_MILESTONES = {
    "vad_endpoint_to_stt_final_ms": ("vad_endpoint", "stt_final"),
    "stt_final_to_agent_request_ms": ("stt_final", "agent_request"),
    "agent_request_to_first_token_ms": ("agent_request", "agent_first"),
    "agent_first_token_to_tts_first_byte_ms": ("agent_first", "tts_first"),
    "vad_endpoint_to_tts_first_byte_ms": ("vad_endpoint", "tts_first"),
    "user_speech_start_to_bot_stopped_ms": ("user_speech_start", "bot_stopped"),
}

_BARGE_IN_RECORDS = frozenset(
    {
        BOT_STARTED_SPEAKING_RECORD_NAME,
        VAD_START_SPEAKING_RECORD_NAME,
        BOT_STOPPED_SPEAKING_RECORD_NAME,
        PLAYBACK_MARK_ACK_RECORD_NAME,
        INTERRUPTION_RECORD_NAME,
    }
)


def drain_ack_indices(names: Sequence[str]) -> frozenset[int]:
    """Return which ``playback_mark_ack`` records mean that the bot went quiet.

    ``names`` holds the record names of one turn in the order of their time, and the result
    holds positions in it. A transport that confirms playback writes such a record about
    every 125 ms while the bot speaks, and one more when everything was played. They have
    the same name, so only the last one before the bot starts or stops counts.
    """
    drain: set[int] = set()
    ack_follows = False
    for index in range(len(names) - 1, -1, -1):
        name = names[index]
        if name == PLAYBACK_MARK_ACK_RECORD_NAME:
            if not ack_follows:
                drain.add(index)
            ack_follows = True
        elif name in (BOT_STARTED_SPEAKING_RECORD_NAME, BOT_STOPPED_SPEAKING_RECORD_NAME):
            ack_follows = False
    return frozenset(drain)


def record_wall_ns(record: Mapping[str, Any]) -> int | None:
    """Return the wall-clock time of a record."""
    return _record_time(record, "wall_ns")


def record_mono_ns(record: Mapping[str, Any]) -> int | None:
    """Return the monotonic time of a record."""
    return _record_time(record, "mono_ns")


def _record_time(record: Mapping[str, Any], clock: str) -> int | None:
    timing = record.get("timing")
    value = timing.get(clock) if isinstance(timing, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def reply_audio_ns(record: Mapping[str, Any]) -> int:
    """Return how long the bot's audio in a ``tts_audio`` record takes to play, else 0."""
    data = record.get("data")
    duration_ms = data.get("duration_ms") if isinstance(data, dict) else None
    if record_name(record) != "tts_audio" or not isinstance(duration_ms, int | float):
        return 0
    duration_ns = duration_ms * 1_000_000
    return max(0, int(duration_ns)) if is_finite_number(duration_ns) else 0


def safe_turn_id(value: Any) -> str | None:
    """Return a turn id, or ``None`` for anything else a damaged bundle may hold there.

    A list or a dict in its place cannot be a dictionary key and would raise.
    """
    return value if isinstance(value, str) and value else None


def _safe_sequence(value: Any) -> int | None:
    """Return a comparable journal sequence, ignoring malformed values."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def summarise_turns(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count the records, stages, audio bytes and errors of each turn."""
    by_turn: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for r in records:
        turn_id = safe_turn_id(r.get("turn_id"))
        if turn_id is None:
            continue
        seq = _safe_sequence(r.get("sequence"))
        bucket = by_turn.get(turn_id)
        if bucket is None:
            bucket = {
                "turn_id": turn_id,
                "first_sequence": seq,
                "last_sequence": seq,
                "first_wall_ns": None,
                "last_wall_ns": None,
                "stage_counts": {},
                "tts_audio_bytes": 0,
                "stt_audio_bytes": 0,
                "interruption_count": 0,
                "error_count": 0,
            }
            by_turn[turn_id] = bucket
            order.append(turn_id)
        if seq is not None:
            if bucket["first_sequence"] is None or seq < bucket["first_sequence"]:
                bucket["first_sequence"] = seq
            if bucket["last_sequence"] is None or seq > bucket["last_sequence"]:
                bucket["last_sequence"] = seq
        wall = record_wall_ns(r)
        if wall is not None:
            if bucket["first_wall_ns"] is None or wall < bucket["first_wall_ns"]:
                bucket["first_wall_ns"] = wall
            if bucket["last_wall_ns"] is None or wall > bucket["last_wall_ns"]:
                bucket["last_wall_ns"] = wall
        data = r.get("data") or {}
        if isinstance(data, dict):
            stage = data.get("stage")
            if isinstance(stage, str):
                bucket["stage_counts"][stage] = bucket["stage_counts"].get(stage, 0) + 1
            audio_bytes = data.get("audio_bytes")
            if r.get("name") == TTS_FRAME_RECORD_NAME and isinstance(audio_bytes, int):
                bucket["tts_audio_bytes"] += audio_bytes
            is_stt_input = stage == "stt" and r.get("name") == STAGE_START_RECORD_NAME
            if is_stt_input and isinstance(audio_bytes, int):
                bucket["stt_audio_bytes"] += audio_bytes
        if r.get("name") == INTERRUPTION_RECORD_NAME:
            bucket["interruption_count"] += 1
        if r.get("error"):
            bucket["error_count"] += 1
    rolled: list[dict[str, Any]] = []
    for turn_id in order:
        bucket = by_turn[turn_id]
        first = bucket["first_wall_ns"]
        last = bucket["last_wall_ns"]
        bucket["wall_ms"] = ((last - first) / 1_000_000) if first and last else None
        rolled.append(bucket)
    return rolled


def build_timeline(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute per-stage spans per turn from stage_start / stage_complete pairs.

    A stage lasts from its first ``stage_start`` to its last ``stage_complete``.  Offsets
    count from the earliest record of the turn.
    """
    by_turn: dict[str, dict[str, Any]] = {}
    for r in records:
        turn_id = safe_turn_id(r.get("turn_id"))
        if turn_id is None:
            continue
        bucket = by_turn.setdefault(
            turn_id,
            {
                "turn_id": turn_id,
                "turn_started_wall_ns": None,
                "turn_ended_wall_ns": None,
                "stages": {},
            },
        )
        wall = record_wall_ns(r)
        if wall is None:
            continue
        if bucket["turn_started_wall_ns"] is None or wall < bucket["turn_started_wall_ns"]:
            bucket["turn_started_wall_ns"] = wall
        if bucket["turn_ended_wall_ns"] is None or wall > bucket["turn_ended_wall_ns"]:
            bucket["turn_ended_wall_ns"] = wall
        data = r.get("data") or {}
        if not isinstance(data, dict):
            continue
        stage = data.get("stage")
        if not isinstance(stage, str):
            continue
        name = r.get("name")
        slot = bucket["stages"].setdefault(
            stage,
            {"stage": stage, "first_wall_ns": None, "last_wall_ns": None, "record_count": 0},
        )
        slot["record_count"] += 1
        if slot["first_wall_ns"] is None or wall < slot["first_wall_ns"]:
            slot["first_wall_ns"] = wall
        if slot["last_wall_ns"] is None or wall > slot["last_wall_ns"]:
            slot["last_wall_ns"] = wall
        if name == STAGE_START_RECORD_NAME and (
            slot.get("started_wall_ns") is None or wall < slot["started_wall_ns"]
        ):
            slot["started_wall_ns"] = wall
        if name == STAGE_COMPLETE_RECORD_NAME and (
            slot.get("completed_wall_ns") is None or wall > slot["completed_wall_ns"]
        ):
            slot["completed_wall_ns"] = wall

    timeline: list[dict[str, Any]] = []
    for turn_id, bucket in by_turn.items():
        turn_start = bucket["turn_started_wall_ns"] or 0
        turn_wall_ms = (
            (bucket["turn_ended_wall_ns"] - turn_start) / 1_000_000
            if bucket["turn_ended_wall_ns"]
            else 0
        )
        spans: list[dict[str, Any]] = []
        for stage_name in STAGE_ORDER:
            slot = bucket["stages"].get(stage_name)
            if slot is None:
                continue
            start_ns = slot.get("started_wall_ns") or slot["first_wall_ns"]
            end_ns = slot.get("completed_wall_ns") or slot["last_wall_ns"]
            if start_ns is None or end_ns is None:
                continue
            span_ms = max(0.0, (end_ns - start_ns) / 1_000_000)
            offset_ms = max(0.0, (start_ns - turn_start) / 1_000_000)
            spans.append(
                {
                    "stage": stage_name,
                    "offset_ms": offset_ms,
                    "duration_ms": span_ms,
                    "record_count": slot["record_count"],
                }
            )
        timeline.append(
            {
                "turn_id": turn_id,
                "wall_ms": turn_wall_ms,
                "spans": spans,
            }
        )
    return timeline


def _delta_ms(start_ns: int | None, end_ns: int | None) -> float | None:
    """Return the time between two moments, or ``None`` when it was not measured.

    The wall clock can step back within a turn (NTP, a suspended laptop). That gives
    ``None`` too: a negative delay means nothing, and a zero would be invented.
    """
    if start_ns is None or end_ns is None or end_ns < start_ns:
        return None
    return (end_ns - start_ns) / 1_000_000


def turn_milestones(records: list[dict[str, Any]]) -> dict[str, dict[str, float | None]]:
    """Return the milestones of each turn, by turn id. See ``docs/latency.md`` for each one.

    A milestone is ``None`` when the turn never reached one of its ends: a typed turn has no
    end of speech, and a failed one may have no audio.
    """
    moments: dict[str, dict[str, int]] = {}
    barge_in: dict[str, list[tuple[int, str]]] = {}
    for r in records:
        turn_id = safe_turn_id(r.get("turn_id"))
        if turn_id is None:
            continue
        turn = moments.setdefault(turn_id, {})
        wall = record_wall_ns(r)
        name = record_name(r)
        if wall is None:
            continue
        moment = _MOMENTS.get(name)
        if moment == "vad_endpoint":
            # A short pause also ends speech, so the last end before the transcript counts.
            if "stt_final" not in turn:
                turn[moment] = wall
        elif moment is not None:
            turn.setdefault(moment, wall)
        if name in _BARGE_IN_RECORDS:
            barge_in.setdefault(turn_id, []).append((wall, name))

    for turn_id, pairs in barge_in.items():
        user_speech_start, bot_stopped = _barge_in_walls(pairs)
        if user_speech_start is not None:
            moments[turn_id]["user_speech_start"] = user_speech_start
        if bot_stopped is not None:
            moments[turn_id]["bot_stopped"] = bot_stopped

    return {
        turn_id: {
            key: _delta_ms(turn.get(start), turn.get(end))
            for key, (start, end) in _MILESTONES.items()
        }
        for turn_id, turn in moments.items()
    }


def _barge_in_walls(pairs: list[tuple[int, str]]) -> tuple[int | None, int | None]:
    """Return when the caller spoke over the bot in one turn, and when the bot went quiet.

    The first speech while the bot speaks counts. ``bot_stopped_speaking`` ends the time in
    which it can happen: later speech, before the bot says something else, is no barge-in.
    ``playback_mark_ack`` does not end it, because it also comes while the bot speaks (see
    :func:`drain_ack_indices`). An interrupted answer writes no ``bot_stopped_speaking``. Its
    ``interruption`` record comes after the audio was cleared, so that is when it went quiet.
    """
    ordered = sorted(pairs, key=lambda pair: pair[0])
    drain_acks = drain_ack_indices([name for _wall, name in ordered])
    bot_speaking = False
    user_speech_start: int | None = None
    interrupted: int | None = None
    for index, (wall, name) in enumerate(ordered):
        if name == BOT_STARTED_SPEAKING_RECORD_NAME:
            bot_speaking = True
        elif name == VAD_START_SPEAKING_RECORD_NAME:
            if bot_speaking and user_speech_start is None:
                user_speech_start = wall
        elif name == INTERRUPTION_RECORD_NAME:
            if user_speech_start is not None and interrupted is None:
                interrupted = wall
        else:
            stopped = name == BOT_STOPPED_SPEAKING_RECORD_NAME
            if user_speech_start is not None and (stopped or index in drain_acks):
                return user_speech_start, wall
            if stopped:
                bot_speaking = False
    return user_speech_start, interrupted


def turn_waterfall(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the :func:`build_timeline` entry of each turn with its milestones.

    Records that were written outside any turn are left out.
    """
    milestones = turn_milestones(records)
    interruptions = {
        turn["turn_id"]: turn["interruption_count"] for turn in summarise_turns(records)
    }
    turns = [turn for turn in build_timeline(records) if turn["turn_id"] != NO_TURN_ID]
    for turn in turns:
        turn["milestones"] = milestones[turn["turn_id"]]
        turn["interruption_count"] = interruptions[turn["turn_id"]]
    return turns


def extract_turn_transcripts(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pull per-turn user transcripts and agent responses out of the journal.

    The debugger transcript panel and the two-source ``easycat diff`` both
    render this, so the projection lives here (dependency-free) rather than in
    the aiohttp-optional ``debugger/server.py``.  Sources:

    - User text: ``stt_final`` event records (``data.text`` / ``data.transcript``).
    - Agent reply: AgentStage ``stage_complete`` records (``data.response``) for
      the basic path; replayed ``agent_delta`` ``TEXT_DELTA`` / ``TEXT_REPLACE``
      records for the streaming path; ``agent_final`` ``data.text`` as the
      non-streaming fallback.

    Each entry keeps the first sequence each side was observed at so callers can
    deep-link to the originating record.
    """
    by_turn: dict[str, dict[str, Any]] = {}
    for r in records:
        turn_id = safe_turn_id(r.get("turn_id"))
        if turn_id is None:
            continue
        bucket = by_turn.setdefault(
            turn_id,
            {
                "turn_id": turn_id,
                "user": "",
                "agent": "",
                "user_seq": None,
                "agent_seq": None,
                "agent_delta_flat": [],
                "agent_delta_parts": {},
                "agent_delta_seq": None,
            },
        )
        name = r.get("name") or ""
        data = r.get("data") or {}
        seq = r.get("sequence")
        if not isinstance(data, dict):
            continue
        if name == STT_FINAL_RECORD_NAME:
            txt = data.get("text") or data.get("transcript")
            if isinstance(txt, str) and txt:
                bucket["user"] = txt
                bucket["user_seq"] = seq
        elif name == STAGE_COMPLETE_RECORD_NAME and data.get("stage") == "agent":
            resp = data.get("response")
            if isinstance(resp, str) and resp:
                bucket["agent"] = resp
                bucket["agent_seq"] = seq
        elif name == AGENT_DELTA_RECORD_NAME:
            _fold_agent_delta_record(bucket, data, seq)
        elif name == "agent_final":
            txt = data.get("text")
            if isinstance(txt, str) and txt and not bucket["agent"]:
                bucket["agent"] = txt
                bucket["agent_seq"] = seq

    transcripts = []
    for turn_id, bucket in by_turn.items():
        if not bucket["agent"]:
            delta_text = _joined_agent_delta_text(bucket)
            if delta_text:
                bucket["agent"] = delta_text
                if bucket["agent_seq"] is None:
                    bucket["agent_seq"] = bucket["agent_delta_seq"]
        bucket.pop("agent_delta_flat", None)
        bucket.pop("agent_delta_parts", None)
        bucket.pop("agent_delta_seq", None)
        transcripts.append(bucket)
    return transcripts


def _fold_agent_delta_record(bucket: dict[str, Any], data: dict[str, Any], seq: Any) -> None:
    """Fold one streamed ``agent_delta`` record into the fallback transcript.

    Mirrors ``AgentTextStream``: an indexed ``TEXT_REPLACE`` overwrites its
    part, an indexed ``TEXT_DELTA`` appends to its part, and records without
    ``part_index`` stay flat appends.
    """
    record_type = data.get("type")
    txt = data.get("text")
    if record_type not in ("TEXT_DELTA", "TEXT_REPLACE") or not isinstance(txt, str):
        return
    part_index = data.get("part_index")
    if isinstance(part_index, int) and not isinstance(part_index, bool):
        parts: dict[int, str] = bucket["agent_delta_parts"]
        if record_type == "TEXT_REPLACE":
            parts[part_index] = txt
        elif txt:
            parts[part_index] = parts.get(part_index, "") + txt
        else:
            return
    elif record_type == "TEXT_DELTA" and txt:
        bucket["agent_delta_flat"].append(txt)
    else:
        return
    if bucket["agent_delta_seq"] is None:
        bucket["agent_delta_seq"] = seq


def _joined_agent_delta_text(bucket: dict[str, Any]) -> str:
    parts: dict[int, str] = bucket["agent_delta_parts"]
    indexed = "".join(parts[index] for index in sorted(parts))
    return "".join(bucket["agent_delta_flat"]) + indexed


__all__ = [
    "STAGE_ORDER",
    "build_timeline",
    "extract_turn_transcripts",
    "record_mono_ns",
    "record_wall_ns",
    "reply_audio_ns",
    "safe_turn_id",
    "summarise_turns",
    "turn_milestones",
    "turn_waterfall",
]
