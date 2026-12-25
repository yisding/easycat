"""A user talks over the bot: how long until the bot is quiet, and what counts as an issue."""

from __future__ import annotations

from typing import Any

import pytest

from easycat.bundles.issues import IssueThresholds, build_issues
from easycat.bundles.turn_timeline import drain_ack_indices, turn_milestones, turn_waterfall

BOT = "bot_started_speaking"
USER = "vad_start_speaking"
INTERRUPTED = "interruption"
STOPPED = "bot_stopped_speaking"
PLAYED = "playback_mark_ack"
"""The transport confirms played audio, about every 125 ms. Only the last one of a reply says that
the bot is quiet now."""

_CUTOFF = "user_speech_start_to_bot_stopped_ms"
_BUDGET_MS = IssueThresholds().barge_in_cutoff_ms
_WINDOW_MS = IssueThresholds().missed_barge_in_window_ms

Moments = list[tuple[float, str]]


def _played(first_ms: int, last_ms: int) -> Moments:
    return [(ms, PLAYED) for ms in range(first_ms, last_ms + 1, 125)]


def _records(moments: Moments) -> list[dict[str, Any]]:
    """The records of one turn, in the order of the list."""
    return [
        {"sequence": i, "name": name, "turn_id": "t1", "timing": {"wall_ns": int(ms * 1_000_000)}}
        for i, (ms, name) in enumerate(moments, start=1)
    ]


def _issue(moments: Moments, code: str) -> dict[str, Any] | None:
    found = [issue for issue in build_issues(_records(moments))["issues"] if issue["code"] == code]
    assert len(found) <= 1
    return found[0] if found else None


# ── The milestone of a turn ──────────────────────────────────────


@pytest.mark.parametrize(
    ("moments", "cutoff_ms"),
    [
        pytest.param([(0, BOT), (100, USER), (400, STOPPED)], 300, id="stopped"),
        pytest.param([(400, STOPPED), (0, BOT), (100, USER)], 300, id="records in another order"),
        pytest.param([(0, BOT), (200, USER), (450, PLAYED)], 250, id="the last audio"),
        pytest.param(
            [(0, BOT), *_played(125, 375), (2000, USER), (2125, PLAYED)],
            125,
            id="audio before the user does not count",
        ),
        pytest.param(
            [(0, BOT), *_played(125, 3000), (2000, USER), (3125, STOPPED)],
            1000,
            id="audio in the middle does not count",
        ),
        pytest.param(
            # An interrupted reply has no record that the bot stopped.
            [(0, BOT), (1000, USER), (1040, INTERRUPTED)],
            40,
            id="interrupted",
        ),
        pytest.param(
            [(0, BOT), (1000, USER), (1040, INTERRUPTED), (1090, PLAYED)],
            90,
            id="the last audio after an interruption",
        ),
        pytest.param([(0, USER), (100, BOT), (500, STOPPED)], None, id="the user came first"),
        pytest.param(
            [(0, BOT), (1000, STOPPED), (3000, USER), (5000, BOT), (7000, STOPPED)],
            None,
            id="between two replies",
        ),
        pytest.param(
            [
                (0, BOT),
                (1000, STOPPED),
                (3000, USER),
                (5000, BOT),
                (6100, USER),
                (6200, STOPPED),
            ],
            100,
            id="in the second reply",
        ),
    ],
)
def test_the_time_from_the_voice_of_the_user_to_silence(
    moments: Moments, cutoff_ms: float | None
) -> None:
    assert turn_milestones(_records(moments))["t1"][_CUTOFF] == cutoff_ms


def test_a_turn_counts_its_interruptions() -> None:
    [turn] = turn_waterfall(_records([(0, "turn_started"), (100, INTERRUPTED)]))
    assert turn["interruption_count"] == 1
    assert "interruption_count" not in turn["milestones"]

    [turn] = turn_waterfall(_records([(0, "stt_final")]))
    assert turn["interruption_count"] == 0
    assert turn["milestones"][_CUTOFF] is None


@pytest.mark.parametrize(
    ("names", "last"),
    [
        ([BOT, PLAYED, PLAYED, STOPPED, BOT, PLAYED, USER, PLAYED], {2, 7}),
        ([BOT, STOPPED], set()),
    ],
)
def test_only_the_last_confirmation_of_each_reply_means_silence(
    names: list[str], last: set[int]
) -> None:
    assert drain_ack_indices(names) == last


# ── slow_barge_in: the bot was interrupted, but late ─────────────


@pytest.mark.parametrize(
    ("moments", "delay_ms"),
    [
        pytest.param([(0, BOT), (100, INTERRUPTED), (900, STOPPED)], 800, id="stopped"),
        pytest.param([(0, BOT), (100, INTERRUPTED), (1000, PLAYED)], 900, id="the last audio"),
        pytest.param(
            [(0, BOT), (100, INTERRUPTED), *_played(125, 3000)], 2900, id="audio goes on"
        ),
    ],
)
def test_a_bot_that_talks_on_after_the_interruption_is_slow(
    moments: Moments, delay_ms: float
) -> None:
    issue = _issue(moments, "slow_barge_in")
    assert issue is not None
    assert issue["severity"] == "warning"
    assert issue["metric"] == "barge_in_cutoff_ms"
    assert issue["value"] == delay_ms
    assert issue["threshold"] == _BUDGET_MS
    assert (issue["stage"], issue["turn_id"]) == ("tts", "t1")


def test_a_bot_that_stops_soon_after_the_interruption_is_not_slow() -> None:
    assert _issue([(0, BOT), (100, INTERRUPTED), (300, STOPPED)], "slow_barge_in") is None


# ── missed_barge_in: the bot was not interrupted in time ─────────

_LATE = 500 + _WINDOW_MS + 100


@pytest.mark.parametrize(
    ("moments", "delay_ms"),
    [
        pytest.param([(0, BOT), (100, USER)], None, id="never stopped"),
        pytest.param(
            [(0, BOT), *_played(125, 375), (500, USER)], None, id="audio before the user"
        ),
        pytest.param([(0, BOT), (500, USER), (_LATE, STOPPED)], _LATE - 500, id="stopped late"),
        pytest.param([(0, BOT), (500, USER), (_LATE, PLAYED)], _LATE - 500, id="last audio late"),
        pytest.param(
            [(0, BOT), (500, USER), (_LATE, INTERRUPTED)], _LATE - 500, id="interrupted late"
        ),
        pytest.param(
            # The interruption comes before the silence, so the silence is what counts.
            [(0, BOT), (500, USER), (_LATE, INTERRUPTED), (_LATE + 400, STOPPED)],
            _LATE - 100,
            id="interrupted late and stopped later",
        ),
        pytest.param(
            [(0, BOT), *_played(125, 5000), (2000, USER)], 3000, id="audio goes on for seconds"
        ),
        pytest.param(
            [(0, BOT), *_played(125, 5000), (2000, USER), (5125, STOPPED)],
            3000,
            id="audio goes on for seconds and stops",
        ),
    ],
)
def test_a_bot_that_does_not_stop_in_time_has_missed_the_user(
    moments: Moments, delay_ms: float | None
) -> None:
    issue = _issue(moments, "missed_barge_in")
    assert issue is not None
    assert issue["severity"] == "warning"
    assert issue["metric"] == "missed_barge_in_window_ms"
    assert issue["threshold"] == _WINDOW_MS
    assert (issue["stage"], issue["turn_id"]) == ("vad", "t1")
    assert issue["value"] == (None if delay_ms is None else pytest.approx(delay_ms))
    if delay_ms is None:
        assert "the bot never stopped" in issue["detail"]
    else:
        assert "never stopped" not in issue["detail"]
        assert f"{delay_ms:.0f}ms" in issue["detail"]


@pytest.mark.parametrize(
    "moments",
    [
        pytest.param([(0, BOT), (100, USER), (300, INTERRUPTED)], id="interrupted"),
        pytest.param([(0, BOT), (100, USER), (500, STOPPED)], id="stopped"),
        pytest.param([(0, BOT), *_played(125, 250), (500, USER), (625, PLAYED)], id="last audio"),
        pytest.param([(0, BOT), *_played(125, 2125), (2000, USER)], id="audio ends soon"),
        pytest.param([(0, USER), (200, "stt_final")], id="the bot is quiet"),
        pytest.param(
            [(0, BOT), (125, PLAYED), (1000, STOPPED), (3000, USER)], id="after the reply"
        ),
    ],
)
def test_a_bot_that_is_quiet_in_time_has_not_missed_the_user(moments: Moments) -> None:
    assert _issue(moments, "missed_barge_in") is None
