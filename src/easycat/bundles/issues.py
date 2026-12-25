"""Find what went wrong in a recording, or in a session that still runs.

:func:`build_issues` reads the journal records and returns a list of issues, the worst
first. The debugger and ``easycat show`` print it. An issue is one of these:

- a record with an error, a tool that failed, a timeout, or an empty transcript;
- a turn or a step of a turn that took too long;
- a barge-in that the bot missed or reacted to slowly;
- recorded audio that is distorted or silent (see :mod:`easycat.bundles.audio_health`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from easycat.bundles.turn_timeline import (
    drain_ack_indices,
    record_wall_ns,
    reply_audio_ns,
    safe_turn_id,
    turn_waterfall,
)
from easycat.journal.record_fields import record_name, record_sequence
from easycat.journal.records import (
    BOT_STARTED_SPEAKING_RECORD_NAME,
    BOT_STOPPED_SPEAKING_RECORD_NAME,
    INTERRUPTION_RECORD_NAME,
    PLAYBACK_MARK_ACK_RECORD_NAME,
    VAD_START_SPEAKING_RECORD_NAME,
)

_SEVERITY_RANK = {"error": 2, "warning": 1, "info": 0}


@dataclass(frozen=True)
class IssueThresholds:
    """From where on something counts as an issue."""

    # The longest turn, without the time in which its reply plays.
    slow_turn_wall_ms: float = 10_000.0
    # (milestone, limit in ms, the stage to look at). ``stt_final_to_agent_request_ms`` is
    # what EasyCat waited, ``agent_request_to_first_token_ms`` what the model took.
    latency_checks: tuple[tuple[str, float, str], ...] = (
        ("vad_endpoint_to_stt_final_ms", 1_500.0, "stt"),
        ("stt_final_to_agent_request_ms", 2_500.0, "agent"),
        ("agent_request_to_first_token_ms", 2_500.0, "agent"),
        ("agent_first_token_to_tts_first_byte_ms", 1_500.0, "tts"),
    )
    # How long the bot may speak on after an interruption.
    barge_in_cutoff_ms: float = 600.0
    # How long the caller may speak over the bot before it reacts at all.
    missed_barge_in_window_ms: float = 1_500.0
    # So many samples in a row at full volume are heard as clipping.
    clip_consecutive: int = 16
    # A caller who is never louder than this has a muted microphone.
    silence_rms: float = 200.0
    # The longest gap in a turn in which nobody says anything.
    dead_air_ms: float = 3_000.0
    # Records with these names are failures, also without an ``error``.
    tool_failure_names: frozenset[str] = frozenset(
        {"tool_call_failed", "tool_error", "tool_call_error"}
    )
    timeout_names: frozenset[str] = frozenset({"timeout", "stage_timeout", "provider_timeout"})


_THRESHOLDS = IssueThresholds()


def _issue(
    *,
    code: str,
    severity: str,
    title: str,
    detail: str,
    turn_id: str | None = None,
    sequence: int | None = None,
    stage: str | None = None,
    metric: str | None = None,
    value: float | None = None,
    threshold: float | None = None,
) -> dict[str, Any]:
    """Make an issue. Every key is always there, so a reader never has to look at ``code``."""
    return {
        "code": code,
        "severity": severity,
        "title": title,
        "detail": detail,
        "turn_id": turn_id,
        "sequence": sequence,
        "stage": stage,
        "metric": metric,
        "value": value,
        "threshold": threshold,
    }


def _error_type(error: Any) -> str | None:
    if isinstance(error, Mapping):
        etype = error.get("type")
        if etype:
            return str(etype)
    return None


def _record_issues(
    records: list[dict[str, Any]], thresholds: IssueThresholds
) -> list[dict[str, Any]]:
    """Flag per-record failures: errors, tool failures, timeouts, empty STT."""
    issues: list[dict[str, Any]] = []
    for record in records:
        name = record_name(record)
        turn_id = safe_turn_id(record.get("turn_id"))
        seq = record_sequence(record)
        data = record.get("data")
        data = data if isinstance(data, dict) else {}
        stage = data.get("stage")
        stage = stage if isinstance(stage, str) else None

        error = record.get("error")
        if error:
            etype = _error_type(error) or "error"
            issues.append(
                _issue(
                    code="record_error",
                    severity="error",
                    title=f"{etype} during {name or 'record'}",
                    detail=(
                        f"A journal record raised {etype}. Open the turn in the "
                        "debugger or replay it to see the failing stage."
                    ),
                    turn_id=turn_id,
                    sequence=seq,
                    stage=stage,
                )
            )
            continue

        if name in thresholds.tool_failure_names:
            tool = data.get("tool_name")
            tool = tool if isinstance(tool, str) and tool else "a tool call"
            issues.append(
                _issue(
                    code="tool_call_failed",
                    severity="error",
                    title=f"Tool call failed ({name})",
                    detail=f"{tool} did not complete successfully.",
                    turn_id=turn_id,
                    sequence=seq,
                    stage=stage or "agent",
                )
            )
        elif name in thresholds.timeout_names:
            issues.append(
                _issue(
                    code="timeout",
                    severity="error",
                    title=f"Timeout ({name})",
                    detail="A stage or provider timed out before completing.",
                    turn_id=turn_id,
                    sequence=seq,
                    stage=stage,
                )
            )
        elif name == "stt_final":
            text = data.get("text") or data.get("transcript")
            if not (isinstance(text, str) and text.strip()):
                issues.append(
                    _issue(
                        code="empty_stt_final",
                        severity="warning",
                        title="Empty transcript committed",
                        detail=(
                            "An stt_final committed with no text, so there was nothing "
                            "to answer. Check VAD endpointing or STT input."
                        ),
                        turn_id=turn_id,
                        sequence=seq,
                        stage=stage or "stt",
                    )
                )
    return issues


def _reply_playing_ms(records: list[dict[str, Any]]) -> dict[str | None, float]:
    """How long each turn's reply played, which an interruption cuts short."""
    audio_ns: dict[str | None, int] = {}
    started: dict[str | None, int] = {}
    ended: dict[str | None, int] = {}
    for record in records:
        turn_id = safe_turn_id(record.get("turn_id"))
        wall = record_wall_ns(record)
        if wall is None:
            continue
        ended[turn_id] = max(wall, ended.get(turn_id, wall))
        if reply_audio_ns(record):
            started[turn_id] = min(wall, started.get(turn_id, wall))
            audio_ns[turn_id] = audio_ns.get(turn_id, 0) + reply_audio_ns(record)
    return {
        turn_id: min(audio_ns[turn_id], ended[turn_id] - started[turn_id]) / 1_000_000
        for turn_id in audio_ns
    }


def _milestone_issues(
    records: list[dict[str, Any]], thresholds: IssueThresholds
) -> list[dict[str, Any]]:
    """Flag slow turns and milestone deltas that exceed their thresholds."""
    issues: list[dict[str, Any]] = []
    reply_ms = _reply_playing_ms(records)
    for turn in turn_waterfall(records):
        turn_id = turn["turn_id"]
        # A turn lasts until its reply has been heard, and a long answer is not
        # a slow one.
        wall_ms = turn["wall_ms"] - reply_ms.get(turn_id, 0.0)
        if wall_ms > thresholds.slow_turn_wall_ms:
            issues.append(
                _issue(
                    code="slow_turn",
                    severity="warning",
                    title="Slow turn",
                    detail=(
                        "This turn took longer than the slow-turn budget, not counting "
                        "the time the reply takes to play. Check the latency waterfall "
                        "to see which stage dominated."
                    ),
                    turn_id=turn_id,
                    metric="wall_without_reply_ms",
                    value=wall_ms,
                    threshold=thresholds.slow_turn_wall_ms,
                )
            )
        for metric, limit, stage in thresholds.latency_checks:
            value = turn["milestones"][metric]
            if value is not None and value > limit:
                issues.append(
                    _issue(
                        code="slow_milestone",
                        severity="warning",
                        title=f"Slow {stage} milestone",
                        detail=(
                            f"{metric} took longer than its {limit:.0f}ms budget. "
                            f"This is on the {stage} critical path."
                        ),
                        turn_id=turn_id,
                        stage=stage,
                        metric=metric,
                        value=value,
                        threshold=limit,
                    )
                )
    return issues


# (time, record name), in the order of the time.
_Moments = list[tuple[int, str]]

_BARGE_IN_RECORDS = frozenset(
    {
        BOT_STARTED_SPEAKING_RECORD_NAME,
        VAD_START_SPEAKING_RECORD_NAME,
        INTERRUPTION_RECORD_NAME,
        BOT_STOPPED_SPEAKING_RECORD_NAME,
        PLAYBACK_MARK_ACK_RECORD_NAME,
    }
)


def _barge_in_cards(
    records: list[dict[str, Any]], thresholds: IssueThresholds
) -> list[dict[str, Any]]:
    """Report a bot that spoke on after an interruption, or never noticed the caller.

    The bot is quiet after ``bot_stopped_speaking``, or after the last
    ``playback_mark_ack`` of what it said (see :func:`drain_ack_indices`).
    """
    by_turn: dict[str, _Moments] = {}
    for record in records:
        turn_id = safe_turn_id(record.get("turn_id"))
        wall = record_wall_ns(record)
        name = record_name(record)
        if turn_id is not None and wall is not None and name in _BARGE_IN_RECORDS:
            by_turn.setdefault(turn_id, []).append((wall, name))

    issues: list[dict[str, Any]] = []
    for turn_id, moments in by_turn.items():
        moments.sort(key=lambda moment: moment[0])
        names = [name for _wall, name in moments]
        quiet = drain_ack_indices(names) | {
            index for index, name in enumerate(names) if name == BOT_STOPPED_SPEAKING_RECORD_NAME
        }
        issues.extend(_slow_barge_in_cards(turn_id, moments, quiet, thresholds))
        issues.extend(_missed_barge_in_cards(turn_id, moments, quiet, thresholds))
    return issues


def _slow_barge_in_cards(
    turn_id: str, moments: _Moments, quiet: frozenset[int], thresholds: IssueThresholds
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for index, (wall, name) in enumerate(moments):
        quiet_after = min((later for later in quiet if later > index), default=None)
        if name != INTERRUPTION_RECORD_NAME or quiet_after is None:
            continue
        delta_ms = (moments[quiet_after][0] - wall) / 1_000_000
        if delta_ms > thresholds.barge_in_cutoff_ms:
            issues.append(
                _issue(
                    code="slow_barge_in",
                    severity="warning",
                    title="Slow barge-in cutoff",
                    detail=(
                        "The bot kept talking after the user interrupted. Tune "
                        "interruption handling so playback stops sooner."
                    ),
                    turn_id=turn_id,
                    stage="tts",
                    metric="barge_in_cutoff_ms",
                    value=delta_ms,
                    threshold=thresholds.barge_in_cutoff_ms,
                )
            )
    return issues


def _reaction_to_speech(
    moments: _Moments, start: int, quiet: frozenset[int], window_ms: float
) -> tuple[bool, float | None, float | None]:
    """Return whether the bot reacted to the speech at *start* in time, and to what.

    The two delays are those until the bot was quiet, and until an interruption before that.
    An interruption in time is enough.  A late one does not say when the bot was quiet, so
    the search goes on.
    """
    interrupted_ms: float | None = None
    for index in range(start + 1, len(moments)):
        wall, name = moments[index]
        delay_ms = (wall - moments[start][0]) / 1_000_000
        if index in quiet:
            return delay_ms <= window_ms, delay_ms, interrupted_ms
        if name == INTERRUPTION_RECORD_NAME:
            if delay_ms <= window_ms:
                return True, None, delay_ms
            if interrupted_ms is None:
                interrupted_ms = delay_ms
    return False, None, interrupted_ms


def _missed_barge_in_detail(
    window_ms: float, stop_delay_ms: float | None, interrupt_delay_ms: float | None
) -> str:
    if stop_delay_ms is not None:
        return (
            "The user started speaking while the bot was talking, and the bot "
            f"did not stop within {window_ms:.0f}ms (it stopped after "
            f"{stop_delay_ms:.0f}ms). Check interruption detection."
        )
    if interrupt_delay_ms is not None:
        return (
            "The user started speaking while the bot was talking, and "
            f"interruption was not detected within {window_ms:.0f}ms (it fired "
            f"after {interrupt_delay_ms:.0f}ms, with no record confirming the "
            "bot itself went quiet). Check interruption detection."
        )
    return (
        "The user started speaking while the bot was talking, but "
        "the bot never stopped. Check interruption detection."
    )


def _missed_barge_in_cards(
    turn_id: str, moments: _Moments, quiet: frozenset[int], thresholds: IssueThresholds
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    window_ms = thresholds.missed_barge_in_window_ms
    bot_speaking = False
    for index, (_wall, name) in enumerate(moments):
        if name == BOT_STARTED_SPEAKING_RECORD_NAME:
            bot_speaking = True
        elif name == BOT_STOPPED_SPEAKING_RECORD_NAME:
            bot_speaking = False
        if name != VAD_START_SPEAKING_RECORD_NAME or not bot_speaking:
            continue
        in_time, quiet_ms, interrupted_ms = _reaction_to_speech(moments, index, quiet, window_ms)
        if not in_time:
            issues.append(
                _issue(
                    code="missed_barge_in",
                    severity="warning",
                    title="Missed barge-in",
                    detail=_missed_barge_in_detail(window_ms, quiet_ms, interrupted_ms),
                    turn_id=turn_id,
                    stage="vad",
                    metric="missed_barge_in_window_ms",
                    value=quiet_ms if quiet_ms is not None else interrupted_ms,
                    threshold=window_ms,
                )
            )
    return issues


def _audio_health_cards(
    records: list[dict[str, Any]],
    thresholds: IssueThresholds,
    artifact_resolver: Callable[[str], bytes | None],
) -> list[dict[str, Any]]:
    """Report recorded audio that is distorted or silent, and long gaps in a turn."""
    # It needs NumPy, and every easycat command imports this module.
    from easycat.bundles.audio_health import (
        RecordedAudio,
        find_clipping,
        find_dead_air,
        find_silent_callers,
    )

    issues: list[dict[str, Any]] = []
    audio = RecordedAudio(artifact_resolver)

    for side, turn_id, sequence in find_clipping(
        records, audio, clip_consecutive=thresholds.clip_consecutive
    ):
        who = "bot output" if side == "bot" else "caller input"
        issues.append(
            _issue(
                code=f"clipping_{side}",
                severity="warning",
                title=f"Clipping in {who}",
                detail=(
                    f"The {who} ran at near-full-scale for a long stretch, which "
                    "distorts the audio. Lower the gain on the offending stage."
                ),
                turn_id=turn_id,
                sequence=sequence,
                stage="tts" if side == "bot" else "stt",
                metric="clip_consecutive",
                threshold=float(thresholds.clip_consecutive),
            )
        )

    silent_callers = find_silent_callers(records, audio, silence_rms=thresholds.silence_rms)
    for turn_id, peak_rms in silent_callers.items():
        issues.append(
            _issue(
                code="near_silent_capture",
                severity="warning",
                title="Near-silent caller capture",
                detail=(
                    "The caller's mic input was nearly silent for the whole turn. "
                    "Check the mic, gain, or transport routing — STT had nothing to "
                    "work with."
                ),
                turn_id=turn_id,
                stage="stt",
                metric="silence_rms",
                value=peak_rms,
                threshold=thresholds.silence_rms,
            )
        )

    for turn_id, gap_ms in find_dead_air(records, dead_air_ms=thresholds.dead_air_ms).items():
        issues.append(
            _issue(
                code="dead_air",
                severity="info",
                title="Dead air during turn",
                detail=(
                    "The bot produced no audio and the caller said nothing for a "
                    "long stretch in this turn. Check for a stalled TTS or agent."
                ),
                turn_id=turn_id,
                metric="dead_air_ms",
                value=gap_ms,
                threshold=thresholds.dead_air_ms,
            )
        )

    return issues


def _sort_key(issue: Mapping[str, Any]) -> tuple[int, str, int, str]:
    sequence = issue["sequence"]
    return (
        -_SEVERITY_RANK[issue["severity"]],
        issue["turn_id"] or "",
        -1 if sequence is None else sequence,
        issue["code"],
    )


def build_issues(
    records: list[dict[str, Any]],
    *,
    artifact_resolver: Callable[[str], bytes | None] | None = None,
) -> dict[str, Any]:
    """Return the issues of a recording, errors first, and how many there are of each severity.

    *artifact_resolver* gives the bytes of an artifact, as ``bundle.artifact_blobs.get``
    does. Without it the recorded audio is not checked.
    """
    thresholds = _THRESHOLDS
    issues = (
        _record_issues(records, thresholds)
        + _milestone_issues(records, thresholds)
        + _barge_in_cards(records, thresholds)
    )
    if artifact_resolver is not None:
        issues += _audio_health_cards(records, thresholds, artifact_resolver)
    issues.sort(key=_sort_key)
    summary = {"error": 0, "warning": 0, "info": 0}
    for issue in issues:
        summary[issue["severity"]] += 1
    return {"issues": issues, "summary": summary, "total": len(issues)}


__all__ = ["IssueThresholds", "build_issues"]
