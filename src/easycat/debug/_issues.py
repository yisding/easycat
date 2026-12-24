"""Heuristic issue detection for debug bundles and live sessions.

``build_issues`` scans a sequence of plain journal-record dicts (as yielded
by :meth:`RunBundle.records` or a live ``JournalView``) and returns a
severity-ranked rollup answering "what went wrong, and where?" without
opening the debugger UI.  It powers the debugger ``/api/issues`` tab and the
``easycat bundles show --issues`` / ``easycat inspect --issues`` CLI surface.

Two kinds of finding are produced:

- **Record-level** — an individual journal record carries an error, names a
  tool/timeout failure, or commits an empty transcript.  These reference the
  offending ``turn_id`` + ``sequence``.
- **Milestone-level** — a per-turn latency delta (computed by
  :func:`easycat.debug._turn_timeline.turn_waterfall`) exceeds its threshold,
  or the turn is slow even without the time its reply takes to play.  These
  reference the ``turn_id`` and the metric/value/threshold that tripped.

All numeric thresholds live in the frozen :class:`IssueThresholds` dataclass
so they are tunable from one place and never scatter as magic numbers.  The
output dict shape is stable so the (generic, no-innerHTML) debugger renderer
and the CLI table can both consume it without per-code special-casing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from easycat.debug._audio_health import (
    AudioSampleCache,
    collect_caller_silence,
    collect_clipping,
    detect_dead_air,
    reply_audio_ns,
)
from easycat.debug._turn_timeline import (
    drain_ack_indices,
    record_wall_ns,
    safe_turn_id,
    turn_waterfall,
)
from easycat.runtime._record_fields import record_name
from easycat.runtime.records import (
    BOT_STARTED_SPEAKING_RECORD_NAME,
    BOT_STOPPED_SPEAKING_RECORD_NAME,
    CONTROL_SIGNAL_RECORD_NAME,
    INTERRUPTION_RECORD_NAME,
    PLAYBACK_MARK_ACK_RECORD_NAME,
    VAD_START_SPEAKING_RECORD_NAME,
)

# Severity rank for sorting (higher = more urgent).  Used to surface errors
# before warnings before info in both the SPA cards and the CLI table.
_SEVERITY_RANK = {"error": 2, "warning": 1, "info": 0}


@dataclass(frozen=True)
class IssueThresholds:
    """All numeric heuristics ``build_issues`` applies, in one tunable place.

    ``latency_checks`` pairs each milestone key with its warn threshold (ms)
    and the stage to blame; the milestone keys mirror the WP3 split chain
    (``stt_final_to_agent_request_ms`` is end-of-turn wait plus dispatch and
    ``agent_request_to_first_token_ms`` is raw LLM TTFT).  ``tool_failure_names``
    and ``timeout_names`` are the record ``name`` sets that flag a failed tool
    call or a timeout even when the record carries no structured ``error``.
    """

    slow_turn_wall_ms: float = 10_000.0
    latency_checks: tuple[tuple[str, float, str], ...] = (
        ("vad_endpoint_to_stt_final_ms", 1_500.0, "stt"),
        ("stt_final_to_agent_request_ms", 2_500.0, "agent"),
        ("agent_request_to_first_token_ms", 2_500.0, "agent"),
        ("agent_first_token_to_tts_first_byte_ms", 1_500.0, "tts"),
    )
    # ``barge_in_cutoff_ms`` is how long the bot may keep talking after a
    # barge-in before the cutoff is "slow"; ``missed_barge_in_window_ms`` is how
    # long the bot may keep playing over a user who started speaking before the
    # turn is flagged as a missed barge-in (the bot never stopped).
    barge_in_cutoff_ms: float = 600.0
    missed_barge_in_window_ms: float = 1_500.0
    # Audio-health heuristics (applied only when ``build_issues`` is given an
    # ``artifact_resolver``).  ``clip_consecutive`` is the run of near-full-scale
    # samples that counts as audible clipping; ``silence_rms`` is the caller-input
    # RMS below which capture is "near silent" (a dead/muted mic); ``dead_air_ms``
    # is the intra-turn gap with no bot output or caller input that counts as
    # dead air; ``audio_stride`` stride-subsamples decoded PCM so a large bundle
    # stays fast.
    clip_consecutive: int = 16
    silence_rms: float = 200.0
    dead_air_ms: float = 3_000.0
    audio_stride: int = 4
    tool_failure_names: frozenset[str] = field(
        default_factory=lambda: frozenset({"tool_call_failed", "tool_error", "tool_call_error"})
    )
    timeout_names: frozenset[str] = field(
        default_factory=lambda: frozenset({"timeout", "stage_timeout", "provider_timeout"})
    )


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
    """Build one issue card with the stable shape the renderers expect.

    Every field is always present so the generic debugger renderer and the
    CLI table never branch on ``code``; optional context is ``None`` when the
    finding has no turn/sequence/metric to point at.
    """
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
        turn_id = record.get("turn_id")
        turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
        seq = record.get("sequence")
        seq = seq if isinstance(seq, int) else None
        data = record.get("data")
        data = data if isinstance(data, dict) else {}
        stage = data.get("stage") or data.get("observed_stage")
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
        turn_id = turn.get("turn_id")
        turn_id = turn_id if isinstance(turn_id, str) and turn_id else None
        # A turn lasts until its reply has been heard, and a long answer is not
        # a slow one.
        wall_ms = float(turn.get("wall_ms") or 0.0) - reply_ms.get(turn_id, 0.0)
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
        milestones = turn.get("milestones") or {}
        for metric, limit, stage in thresholds.latency_checks:
            value = milestones.get(metric)
            if isinstance(value, int | float) and value > limit:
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
                        value=float(value),
                        threshold=limit,
                    )
                )
    return issues


# Barge-in record names.  An ``interruption`` (or fanned ``control_signal``
# with ``signal_kind == "interrupt"``) is an acted-on barge-in; a user starting
# to talk over the bot is ``vad_start_speaking`` inside a playback window opened
# by ``bot_started_speaking``.
#
# ``playback_mark_ack`` is the subtle one, and it is wrong in both directions to
# treat it as "the bot went quiet".  Transports with playback acknowledgements
# emit one every ``_playback_mark_bytes_interval`` bytes (~125ms) while audio is
# still streaming and one more when the send queue drains — same record name for
# both.  So:
#
# - only ``bot_stopped_speaking`` CLOSES the playback window; closing on an ack
#   would drop every barge-in that happens after the first ack, and
# - only a DRAIN ack (the last of its playback run, see
#   :func:`easycat.debug._turn_timeline.drain_ack_indices`) counts as the bot
#   going quiet; accepting a mid-playback progress ack would resolve every
#   missed barge-in ~125ms after it started, which is exactly the case this
#   card exists to report.
#
# This mirrors ``easycat.debug._turn_timeline._barge_in_walls``, so the issue
# cards and the ``user_speech_start_to_bot_stopped_ms`` milestone agree on the
# same journal.
_INTERRUPTION = INTERRUPTION_RECORD_NAME
_CONTROL_SIGNAL = CONTROL_SIGNAL_RECORD_NAME
_BOT_STARTED_SPEAKING = BOT_STARTED_SPEAKING_RECORD_NAME
_VAD_START_SPEAKING = VAD_START_SPEAKING_RECORD_NAME
_BOT_STOPPED_NAMES = frozenset({BOT_STOPPED_SPEAKING_RECORD_NAME, PLAYBACK_MARK_ACK_RECORD_NAME})
_BOT_WINDOW_CLOSED = BOT_STOPPED_SPEAKING_RECORD_NAME


def _is_interruption(record: Mapping[str, Any]) -> bool:
    """True when *record* is a barge-in (legacy event or fanned control signal)."""
    name = record.get("name")
    if name == _INTERRUPTION:
        return True
    if name == _CONTROL_SIGNAL:
        data = record.get("data")
        if isinstance(data, dict) and data.get("signal_kind") == "interrupt":
            return True
    return False


def _barge_in_cards(
    records: list[dict[str, Any]], thresholds: IssueThresholds
) -> list[dict[str, Any]]:
    """Flag slow barge-in cutoffs and missed barge-ins per turn.

    Detection is pure wall-clock ordering: an ``interruption`` whose next
    bot-quiet marker lands more than ``barge_in_cutoff_ms`` later is a
    ``slow_barge_in``; a ``vad_start_speaking`` inside an open playback window
    with no interruption and no bot-quiet marker within
    ``missed_barge_in_window_ms`` is a ``missed_barge_in`` (the bot talked over
    the user).  "Bot quiet" is ``bot_stopped_speaking`` or a drain
    ``playback_mark_ack``; mid-playback progress acks are not, so both walkers
    take the per-turn drain-ack indices computed here.
    """
    by_turn: dict[str, list[tuple[int, str, bool]]] = {}
    for record in records:
        turn_id = safe_turn_id(record.get("turn_id"))
        if turn_id is None:
            continue
        wall = record_wall_ns(record)
        if wall is None:
            continue
        name = record_name(record)
        if _is_interruption(record):
            by_turn.setdefault(turn_id, []).append((wall, _INTERRUPTION, True))
        elif name in (_BOT_STARTED_SPEAKING, _VAD_START_SPEAKING) or name in _BOT_STOPPED_NAMES:
            by_turn.setdefault(turn_id, []).append((wall, str(name), False))

    issues: list[dict[str, Any]] = []
    for turn_id, raw in by_turn.items():
        ordered = sorted(raw, key=lambda item: item[0])
        drain_acks = drain_ack_indices([name for _wall, name, _interrupt in ordered])
        issues.extend(_slow_barge_in_cards(turn_id, ordered, drain_acks, thresholds))
        issues.extend(_missed_barge_in_cards(turn_id, ordered, drain_acks, thresholds))
    return issues


def _slow_barge_in_cards(
    turn_id: str,
    ordered: list[tuple[int, str, bool]],
    drain_acks: frozenset[int],
    thresholds: IssueThresholds,
) -> list[dict[str, Any]]:
    """Flag barge-ins the bot kept talking through for too long.

    The cutoff ends at the first record that really means the bot went quiet:
    ``bot_stopped_speaking`` or a drain ``playback_mark_ack``.  A mid-playback
    progress ack would stop the clock ~125ms after the interruption on every
    ack-emitting transport and hide the slow cutoff it is meant to expose.
    """
    issues: list[dict[str, Any]] = []
    for index, (wall, _name, is_interruption) in enumerate(ordered):
        if not is_interruption:
            continue
        stop_wall = next(
            (
                w
                for offset, (w, n, _i) in enumerate(ordered[index + 1 :], index + 1)
                if n == _BOT_WINDOW_CLOSED or offset in drain_acks
            ),
            None,
        )
        if stop_wall is None:
            continue
        delta_ms = (stop_wall - wall) / 1_000_000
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


def _resolve_missed_barge_in(
    wall: int,
    tail: list[tuple[int, str, bool]],
    start_offset: int,
    drain_acks: frozenset[int],
    window_ms: float,
) -> tuple[bool, float | None, float | None]:
    """Scan forward from a barge-in candidate for what (if anything) resolved it.

    Returns ``(resolved, stop_delay_ms, interrupt_delay_ms)``. ``stop_delay_ms``
    is the delay to a genuine bot-quiet marker (``bot_stopped_speaking`` or a
    drain ack), set whenever one is found regardless of whether it lands
    inside the window. ``interrupt_delay_ms`` is the delay to an
    ``interruption`` record found *before* any bot-quiet marker — interruption
    only means firing was attempted, not that the bot's audio actually
    stopped, so it never overrides a real stop marker and scanning continues
    past it looking for one.
    """
    interrupt_delay_ms: float | None = None
    for offset, (next_wall, next_name, next_interrupt) in enumerate(tail, start_offset):
        is_stop_marker = next_name == _BOT_WINDOW_CLOSED or offset in drain_acks
        if not is_stop_marker and not next_interrupt:
            continue
        delay_ms = (next_wall - wall) / 1_000_000
        if is_stop_marker:
            return delay_ms <= window_ms, delay_ms, interrupt_delay_ms
        if interrupt_delay_ms is None:
            interrupt_delay_ms = delay_ms
        if delay_ms <= window_ms:
            return True, None, interrupt_delay_ms
        # The interruption fired outside the window; keep scanning for the
        # bot-quiet marker that actually proves the bot's audio stopped.
    return False, None, interrupt_delay_ms


def _missed_barge_in_detail(
    window_ms: float, stop_delay_ms: float | None, interrupt_delay_ms: float | None
) -> str:
    """Word the card from what actually resolved it, never claiming more."""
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
    turn_id: str,
    ordered: list[tuple[int, str, bool]],
    drain_acks: frozenset[int],
    thresholds: IssueThresholds,
) -> list[dict[str, Any]]:
    """Flag user speech inside a playback window that nothing ever stopped.

    ``bot_started_speaking`` opens the window and only ``bot_stopped_speaking``
    closes it, so a run of mid-playback ``playback_mark_ack`` records keeps the
    bot "speaking" and later speech is still a barge-in candidate.  Those same
    progress acks do not resolve the candidate either: a missed barge-in means
    the bot kept streaming, so acks keep arriving every ~125ms and the first one
    after the user spoke would always land inside the window.  Only a drain ack
    (the last of its playback run) is the bot actually going quiet.
    """
    issues: list[dict[str, Any]] = []
    bot_speaking = False
    for index, (wall, name, is_interruption) in enumerate(ordered):
        if name == _BOT_STARTED_SPEAKING:
            bot_speaking = True
            continue
        if name == _BOT_WINDOW_CLOSED:
            bot_speaking = False
            continue
        if name != _VAD_START_SPEAKING or not bot_speaking:
            continue
        # User started speaking over the bot. A miss is when nothing resolved
        # the candidate within the window; a resolving record found later
        # still tells us when (if ever) the bot's audio actually stopped, so
        # the card can say that instead of falsely claiming it never did.
        resolved, stop_delay_ms, interrupt_delay_ms = _resolve_missed_barge_in(
            wall, ordered[index + 1 :], index + 1, drain_acks, thresholds.missed_barge_in_window_ms
        )
        if not resolved:
            issues.append(
                _issue(
                    code="missed_barge_in",
                    severity="warning",
                    title="Missed barge-in",
                    detail=_missed_barge_in_detail(
                        thresholds.missed_barge_in_window_ms, stop_delay_ms, interrupt_delay_ms
                    ),
                    turn_id=turn_id,
                    stage="vad",
                    metric="missed_barge_in_window_ms",
                    value=stop_delay_ms if stop_delay_ms is not None else interrupt_delay_ms,
                    threshold=thresholds.missed_barge_in_window_ms,
                )
            )
    return issues


def _audio_health_cards(
    records: list[dict[str, Any]],
    thresholds: IssueThresholds,
    artifact_resolver: Callable[[str], bytes | None],
) -> list[dict[str, Any]]:
    """Decode stored PCM artifacts and flag clipping/silence/dead-air defects.

    Only runs when ``build_issues`` is given an ``artifact_resolver`` (None
    keeps the WP4 record-only contract).  Bot output (``tts_frame``) and caller
    input (``stt`` ``stage_start``) are decoded stdlib-only and bounded by
    ``audio_stride`` plus a per-blob byte cap.
    """
    issues: list[dict[str, Any]] = []
    sample_cache = AudioSampleCache(artifact_resolver, stride=thresholds.audio_stride)

    for side, turn_id, sequence in collect_clipping(
        records,
        artifact_resolver,
        stride=thresholds.audio_stride,
        clip_consecutive=thresholds.clip_consecutive,
        sample_cache=sample_cache,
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

    for turn_id, peak_rms in collect_caller_silence(
        records,
        artifact_resolver,
        stride=thresholds.audio_stride,
        silence_rms=thresholds.silence_rms,
        sample_cache=sample_cache,
    ).items():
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

    for turn_id, gap_ms in detect_dead_air(records, dead_air_ms=thresholds.dead_air_ms).items():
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
    """Errors before warnings before info, then stable by turn/sequence/code."""
    rank = _SEVERITY_RANK.get(str(issue.get("severity")), 0)
    turn_id = issue.get("turn_id")
    turn_id = turn_id if isinstance(turn_id, str) else ""
    sequence = issue.get("sequence")
    sequence = sequence if isinstance(sequence, int) else -1
    code = str(issue.get("code") or "")
    return (-rank, turn_id, sequence, code)


def build_issues(
    records: list[dict[str, Any]],
    *,
    artifact_resolver: Callable[[str], bytes | None] | None = None,
) -> dict[str, Any]:
    """Scan journal records and return a severity-ranked issue rollup.

    Returns ``{"issues": [...], "summary": {"error": int, "warning": int,
    "info": int}, "total": int}``.  ``issues`` is sorted error-before-warning
    (then by turn id, sequence, and code) so the most urgent findings render
    first.  The shape is stable across an empty journal (no issues, all-zero
    summary) so callers never special-case the no-findings path.

    When *artifact_resolver* is provided (a ``ref -> bytes | None`` callable,
    e.g. ``bundle.artifact_blobs.get`` or ``DebuggerSource.artifact``), stored
    PCM artifacts are decoded to add audio-health cards (clipping, near-silent
    capture, dead air).  Passing ``None`` (the default) skips that work and
    preserves the record-only contract for callers without artifact bytes.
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
        severity = str(issue.get("severity"))
        if severity in summary:
            summary[severity] += 1
    return {"issues": issues, "summary": summary, "total": len(issues)}


__all__ = ["IssueThresholds", "build_issues"]
