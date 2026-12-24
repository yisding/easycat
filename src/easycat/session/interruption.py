"""Audio-byte estimation for barge-in / interruption handling.

Pure functions that map TTS audio byte counts back to estimated spoken
text, used by the Session to tell the agent what the user actually heard
before interrupting.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any, NamedTuple

from easycat.agents.base import INTERRUPTION_NOTE
from easycat.text.sentences import is_word_char
from easycat.tts.input import TTSInput, strip_ssml_tags

if TYPE_CHECKING:
    from easycat.cancel import CancelToken
    from easycat.session._turn_context import TurnContext

logger = logging.getLogger(__name__)

# Typical speaking speed, about 150 words a minute. Used only to judge how much
# of a sentence was spoken when a barge-in stops it before its full audio
# length is known and no finished sentence in the reply gives a better figure.
_DEFAULT_SPEECH_CHARS_PER_SECOND = 15.0

# Texts whose lengths multiply to more than this are mapped by proportion
# instead of being compared, which would hold up the event loop.
_MAX_TEXT_COMPARISON = 1_000_000


def notify_bridge_interruption(
    agent: Any,
    delivered_text: str,
    mode: str,
    *,
    ctx: Any | None = None,
    turn_id: str | None = None,
) -> bool:
    """Tell the agent about an interruption through ``apply_interruption``.

    ``mode="truncate"`` makes the bridge rewrite the last assistant message to
    what was actually heard.  ``mode="message"`` passes a note instead, and the
    bridge adds that to its history.  Returns ``True`` on success, ``False`` if
    the bridge raised.

    ``agent`` is normally the :class:`~easycat.session._stages.agent.AgentStage`, which
    accepts ``ctx`` / ``turn_id`` so the change is journaled.  They are only
    passed when a ``ctx`` is supplied, so a plain bridge works here too.
    """
    note = INTERRUPTION_NOTE if mode == "message" else None
    journal_kwargs: dict[str, Any] = {}
    if ctx is not None:
        journal_kwargs = {"ctx": ctx, "turn_id": turn_id}
    try:
        agent.apply_interruption(delivered_text, note=note, **journal_kwargs)
        return True
    except Exception:
        logger.debug("bridge interruption notification failed", exc_info=True)
        return False


@dataclass(frozen=True)
class InterruptionNotification:
    """Summary of an interruption notification sent to the agent."""

    mode: str
    text_spoken: str
    notified: bool


@dataclass(frozen=True)
class RewrittenTTSInput(TTSInput):
    """A payload whose text output processors changed for the voice.

    Keeps the agent's own words, because those are what an interrupted agent
    has to remember: it never wrote "shi-vawn", it wrote "Siobhan".
    """

    agent_text: str = ""


class TtsChunk(NamedTuple):
    """A sentence-level TTS call's contribution to the playback timeline.

    Shared shape consumed by both :func:`_estimate_text_spoken` and
    :func:`_all_tts_audio_delivered`.  Producers (``TurnRunner._process_tts``)
    construct these explicitly; being a :class:`NamedTuple` it also stays
    tuple-compatible, so positional unpacking below keeps working.
    """

    text: str
    audio_bytes: int
    completed: bool
    agent_text: str | None = None
    """What the agent wrote, when output processors changed it for the voice."""

    @classmethod
    def for_payload(cls, payload: TTSInput, audio_bytes: int, completed: bool) -> TtsChunk:
        agent_text = payload.agent_text if isinstance(payload, RewrittenTTSInput) else None
        return cls(
            _text_for_estimation_timeline(payload), audio_bytes, completed, agent_text=agent_text
        )

    def written(self, spoken: str) -> str:
        """The agent's own words for ``spoken``, a first part of this chunk's text."""
        if self.agent_text is None:
            return spoken
        voiced = _cleanup_estimation_text(self.text)
        heard = len(_cleanup_estimation_text(spoken))
        chars = _matching_length(voiced, self.agent_text, heard)
        return _truncate_partial_text_to_boundary(self.agent_text, chars)


def _matching_length(voiced: str, written: str, heard: int) -> int:
    """How much of ``written`` corresponds to the first ``heard`` chars of ``voiced``."""
    if heard <= 0:
        return 0
    if heard >= len(voiced):
        return len(written)
    if len(voiced) * len(written) > _MAX_TEXT_COMPARISON:
        return heard * len(written) // len(voiced)
    comparison = SequenceMatcher(None, voiced, written, autojunk=False)
    for _tag, voiced_from, voiced_to, written_from, written_to in comparison.get_opcodes():
        if heard < voiced_to:
            share = (heard - voiced_from) / (voiced_to - voiced_from)
            return written_from + int(share * (written_to - written_from))
    return len(written)


def _full_audio_bytes(
    chunk: TtsChunk,
    tts_chunks: list[TtsChunk],
    bytes_per_second: float,
) -> int:
    """Audio bytes the whole of ``chunk`` would have taken to say.

    Known when synthesis completed. When a barge-in stopped it, the audio made
    so far covers only the start of the text, so the length is estimated from
    this reply's own finished sentences, or a typical speaking speed.
    """
    text, audio_bytes, completed = chunk[:3]
    if completed or bytes_per_second <= 0:
        return audio_bytes
    finished = [(len(t), b) for t, b, done, *_ in tts_chunks if done and t and b > 0]
    if finished:
        bytes_per_char = sum(b for _, b in finished) / sum(chars for chars, _ in finished)
    else:
        bytes_per_char = bytes_per_second / _DEFAULT_SPEECH_CHARS_PER_SECOND
    return max(audio_bytes, int(len(text) * bytes_per_char))


def _estimate_text_spoken(
    tts_chunks: list[TtsChunk],
    audio_bytes_sent: int,
    *,
    bytes_per_second: float = 0.0,
) -> str:
    """Estimate what text the user heard based on TTS audio delivered.

    Each entry in *tts_chunks* is a :class:`TtsChunk` (or the equivalent
    ``(text, audio_bytes, completed)`` tuple) for a sentence-level TTS call.
    *audio_bytes_sent* is the total audio bytes that were actually sent to the
    transport before the barge-in flush.  *bytes_per_second* is the playout
    rate of that audio; with it, a sentence whose synthesis was cut off counts
    only the part that had been made (see :func:`_full_audio_bytes`).

    Walks through the chunks in order, subtracting each chunk's audio from
    the bytes-sent budget.  When the budget runs out mid-chunk, the text is
    proportionally estimated (assumes roughly linear text → audio mapping
    within a single sentence — not perfect, but a practical heuristic).
    """
    if not tts_chunks or audio_bytes_sent <= 0:
        return ""

    remaining = audio_bytes_sent
    spoken = ""
    for chunk in (TtsChunk(*chunk) for chunk in tts_chunks):
        chunk_text, chunk_audio = chunk.text, chunk.audio_bytes
        if chunk_audio <= 0:
            # No audio produced for this chunk (e.g. cancelled before any
            # data) — skip.
            continue
        full_audio = _full_audio_bytes(chunk, tts_chunks, bytes_per_second)
        if remaining >= full_audio:
            # This entire chunk was delivered.
            spoken += chunk_text if chunk.agent_text is None else chunk.agent_text
            remaining -= full_audio
        else:
            # Partial chunk — estimate by fraction of audio delivered.
            fraction = min(remaining, chunk_audio) / full_audio
            chars = int(len(chunk_text) * fraction)
            spoken += chunk.written(_truncate_partial_text_to_boundary(chunk_text, chars))
            break
    return spoken


def _all_tts_audio_delivered(
    tts_chunks: list[TtsChunk],
    audio_bytes_delivered: int,
) -> bool:
    """Whether all synthesized TTS audio has been delivered/heard.

    ``audio_bytes_delivered`` should be the estimated bytes actually
    delivered/heard/acknowledged, not merely bytes written to the transport.
    """
    if not tts_chunks:
        return False
    if not all(chunk[2] for chunk in tts_chunks):
        return False
    total_audio = sum(max(chunk[1], 0) for chunk in tts_chunks)
    return audio_bytes_delivered >= total_audio


def _send_log_base_heard_bytes(
    cutoff_time: float | None,
    *,
    send_log_base_bytes: int,
    send_log_base_playout_start: float | None,
    send_log_base_playout_cursor: float | None,
) -> int:
    """Return evicted send-log bytes known to be heard by ``cutoff_time``."""
    base_bytes = max(send_log_base_bytes, 0)
    if cutoff_time is None:
        return base_bytes
    if (
        send_log_base_playout_start is None
        or send_log_base_playout_cursor is None
        or cutoff_time >= send_log_base_playout_cursor
    ):
        return base_bytes
    if cutoff_time <= send_log_base_playout_start:
        return 0
    duration_s = send_log_base_playout_cursor - send_log_base_playout_start
    if duration_s <= 0:
        return base_bytes
    elapsed_s = cutoff_time - send_log_base_playout_start
    return int(base_bytes * (elapsed_s / duration_s))


def _audio_bytes_likely_heard(
    send_log: list[tuple[float, int, float]],
    cutoff_time: float | None,
    *,
    send_log_base_bytes: int = 0,
    send_log_base_playout_start: float | None = None,
    send_log_base_playout_cursor: float | None = None,
) -> int:
    """Estimate bytes likely heard by ``cutoff_time``.

    ``send_log`` entries are ``(send_time, bytes_sent, chunk_duration_ms)``.
    Chunks are modeled as serial playback with a virtual playout cursor:
    each chunk starts at ``max(send_time, previous_chunk_end)`` and then
    plays linearly over its own duration.
    """
    base_heard = _send_log_base_heard_bytes(
        cutoff_time,
        send_log_base_bytes=send_log_base_bytes,
        send_log_base_playout_start=send_log_base_playout_start,
        send_log_base_playout_cursor=send_log_base_playout_cursor,
    )
    if not send_log:
        return base_heard
    if cutoff_time is None:
        return base_heard + sum(max(size, 0) for _, size, _ in send_log)

    heard = base_heard
    playout_cursor = send_log_base_playout_cursor

    for send_time, size, duration_ms in send_log:
        size = max(size, 0)
        if size == 0:
            continue

        start_time = send_time
        if playout_cursor is not None and playout_cursor > start_time:
            start_time = playout_cursor

        if duration_ms <= 0:
            if start_time <= cutoff_time:
                heard += size
            continue

        duration_s = duration_ms / 1000.0
        end_time = start_time + duration_s
        playout_cursor = end_time

        elapsed_ms = (cutoff_time - start_time) * 1000.0
        if elapsed_ms <= 0:
            continue
        if elapsed_ms >= duration_ms:
            heard += size
            continue
        heard += int(size * (elapsed_ms / duration_ms))
    return heard


def _audio_bytes_acknowledged(
    playback_ack_log: list[tuple[float, int]],
    cutoff_time: float | None,
) -> int:
    """Return acknowledged bytes at or before ``cutoff_time``."""
    if not playback_ack_log:
        return 0
    if cutoff_time is None:
        return max(0, playback_ack_log[-1][1])

    acknowledged = 0
    for ack_time, acked_bytes in playback_ack_log:
        if ack_time > cutoff_time:
            break
        acknowledged = max(acknowledged, max(acked_bytes, 0))
    return acknowledged


def _audio_bytes_per_second_from_send_log(send_log: list[tuple[float, int, float]]) -> float:
    """Estimate playout bytes/second from send-log durations."""
    total_bytes = 0
    total_duration_ms = 0.0
    for _, size, duration_ms in send_log:
        size = max(size, 0)
        if size <= 0 or duration_ms <= 0:
            continue
        total_bytes += size
        total_duration_ms += duration_ms
    if total_bytes <= 0 or total_duration_ms <= 0:
        return 0.0
    return (total_bytes * 1000.0) / total_duration_ms


def _latest_playback_ack_time(
    playback_ack_log: list[tuple[float, int]],
    cutoff_time: float | None,
) -> float | None:
    """Return the latest ack timestamp at or before ``cutoff_time``."""
    latest: float | None = None
    for ack_time, _ in playback_ack_log:
        if cutoff_time is not None and ack_time > cutoff_time:
            break
        latest = ack_time
    return latest


def _audio_bytes_likely_heard_hybrid(
    send_log: list[tuple[float, int, float]],
    playback_ack_log: list[tuple[float, int]],
    cutoff_time: float | None,
    *,
    ack_stale_ms: int,
    ack_tail_cap_ms: int,
    send_log_base_bytes: int = 0,
    send_log_base_playout_start: float | None = None,
    send_log_base_playout_cursor: float | None = None,
) -> int:
    """Estimate heard bytes using playback acks with heuristic stale fallback."""
    heuristic_heard = _audio_bytes_likely_heard(
        send_log,
        cutoff_time,
        send_log_base_bytes=send_log_base_bytes,
        send_log_base_playout_start=send_log_base_playout_start,
        send_log_base_playout_cursor=send_log_base_playout_cursor,
    )
    if cutoff_time is None or not playback_ack_log:
        return heuristic_heard

    acked_heard = _audio_bytes_acknowledged(playback_ack_log, cutoff_time)
    if acked_heard <= 0:
        return heuristic_heard

    # Fresh-ack path: acknowledgements cap the timing estimate.
    heard = min(heuristic_heard, acked_heard)

    latest_ack_time = _latest_playback_ack_time(playback_ack_log, cutoff_time)
    if latest_ack_time is None:
        return heard

    bytes_per_second = _audio_bytes_per_second_from_send_log(send_log)
    if bytes_per_second <= 0:
        return heard

    ack_age_ms = max(0.0, (cutoff_time - latest_ack_time) * 1000.0)
    unacked_tail_bytes = max(0, heuristic_heard - acked_heard)
    unacked_tail_ms = (unacked_tail_bytes / bytes_per_second) * 1000.0
    is_stale = ack_age_ms > ack_stale_ms or unacked_tail_ms > ack_stale_ms
    if not is_stale:
        return heard

    if ack_tail_cap_ms <= 0:
        return heard
    tail_cap_bytes = int(bytes_per_second * (ack_tail_cap_ms / 1000.0))
    if tail_cap_bytes <= 0:
        return heard
    return min(heuristic_heard, acked_heard + tail_cap_bytes)


def estimate_and_notify_interruption(
    agent: Any,
    token: CancelToken | None,
    turn: TurnContext,
    tts_chunks: list[TtsChunk],
    *,
    tts_playback_started: bool,
    tts_playback_cut_short: bool = False,
    interrupted: bool,
    interruption_mode: str,
    latency_compensation_ms: int,
    ack_stale_ms: int,
    ack_tail_cap_ms: int,
    ctx: Any | None = None,
) -> InterruptionNotification | None:
    """Estimate what the user heard and notify the agent of the interruption.

    Called after a streaming turn completes when the user barged in.
    Compares audio bytes sent to the transport against per-chunk TTS
    production to estimate what text was actually heard.

    ``cancelled_during_playback`` requires the playback to have been *cut
    short* by the cancelled token (``tts_playback_cut_short``), not merely
    started. ``token.is_cancelled`` now flips synchronously on
    ``cancel()`` (the asyncio.Event ``set`` is deferred onto the loop), so a
    turn that finished speaking and only afterwards had its token cancelled
    by a *later* turn's barge-in would otherwise be retro-truncated to what
    was "heard" at the (now bogus) cutoff — clobbering its committed history.
    """
    cancelled_during_playback = bool(
        token and token.is_cancelled and tts_playback_started and tts_playback_cut_short
    )
    if not (interrupted or cancelled_during_playback):
        return None

    cutoff_time = token.cancelled_at if token is not None else None
    if cutoff_time is None:
        cutoff_time = turn.last_barge_in_time
    if cutoff_time is not None and latency_compensation_ms > 0:
        cutoff_time -= latency_compensation_ms / 1000.0

    heard_bytes = _audio_bytes_likely_heard_hybrid(
        list(turn.audio_send_log),
        list(turn.playback_ack_log),
        cutoff_time,
        ack_stale_ms=ack_stale_ms,
        ack_tail_cap_ms=ack_tail_cap_ms,
        send_log_base_bytes=turn.audio_send_log_base_bytes,
        send_log_base_playout_start=turn.audio_send_log_base_playout_start,
        send_log_base_playout_cursor=turn.audio_send_log_base_playout_cursor,
    )

    if not _all_tts_audio_delivered(tts_chunks, heard_bytes):
        text_spoken = _cleanup_estimation_text(
            _estimate_text_spoken(
                tts_chunks,
                heard_bytes,
                bytes_per_second=_audio_bytes_per_second_from_send_log(list(turn.audio_send_log)),
            )
        )
        notified = notify_bridge_interruption(
            agent,
            text_spoken,
            interruption_mode,
            ctx=ctx,
            turn_id=turn.id,
        )
        return InterruptionNotification(
            mode=interruption_mode,
            text_spoken=text_spoken,
            notified=notified,
        )
    return None


# ── Text that the estimate measures ─────────────────────────────────

_PAUSE_MARKER = ""
_PAUSE_CHARS_PER_SECOND = 14.0
# TTS providers cap an SSML break at about 5-10 s; clamping here also bounds
# the marker allocation for an arbitrarily large ``time`` value.
_MAX_ESTIMATION_BREAK_MS = 10_000.0


def _text_for_estimation_timeline(payload: TTSInput) -> str:
    """Return text used for interruption timeline estimation.

    For SSML payloads, explicit ``<break .../>`` pauses are expanded
    into synthetic marker characters so byte→text interpolation accounts
    for non-spoken silence regions.
    """
    if payload.format != "ssml":
        return payload.text

    def _break_repl(match: re.Match[str]) -> str:
        attrs = match.group(1)
        time_match = re.search(
            r"""time\s*=\s*(['"])\s*((?:\d+(?:\.\d+)?)|(?:\.\d+))\s*(ms|s)\s*\1""",
            attrs,
            flags=re.IGNORECASE,
        )
        ms = 0.0
        if time_match:
            amount = float(time_match.group(2))
            unit = time_match.group(3).lower()
            ms = amount if unit == "ms" else amount * 1000.0
        ms = min(ms, _MAX_ESTIMATION_BREAK_MS)
        count = max(1, round((ms / 1000.0) * _PAUSE_CHARS_PER_SECOND)) if ms > 0 else 1
        return _PAUSE_MARKER * count

    with_markers = re.sub(r"<break\b([^>]*)/>", _break_repl, payload.text, flags=re.IGNORECASE)
    return strip_ssml_tags(with_markers)


def _cleanup_estimation_text(text: str) -> str:
    """Remove synthetic pause markers from estimated spoken text."""
    return text.replace(_PAUSE_MARKER, "")


def _truncate_partial_text_to_boundary(text: str, chars: int) -> str:
    """Trim a partial text estimate to a safer boundary.

    If the proportional cut lands in the middle of a word, trim back to
    the nearest non-word boundary so interruption context looks less
    noisy.  ``is_word_char`` treats every alphanumeric character
    (including CJK) as word, so this is effectively a no-op for
    languages without whitespace word boundaries.
    """
    if chars <= 0:
        return ""
    if chars >= len(text):
        return text

    prefix = text[:chars]
    next_char = text[chars]

    # If the cut already lands on a boundary, keep the proportional
    # estimate as-is.
    if (not is_word_char(prefix[-1])) or (not is_word_char(next_char)):
        return prefix

    # Otherwise trim back to the nearest safe boundary in the prefix.
    for i in range(len(prefix) - 1, -1, -1):
        if not is_word_char(prefix[i]):
            return prefix[: i + 1]

    # Single long token with no internal boundary; keep the proportional
    # cut.
    return prefix
