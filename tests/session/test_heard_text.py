"""How much of an interrupted reply the user has heard."""

from __future__ import annotations

import pytest

from easycat.cancel import CancelToken
from easycat.session._turn_context import TURN_AUDIO_LOG_MAXLEN, TurnContext
from easycat.session.interruption import (
    TtsChunk,
    _all_tts_audio_delivered,
    _audio_bytes_acknowledged,
    _audio_bytes_likely_heard,
    _audio_bytes_likely_heard_hybrid,
    _cleanup_estimation_text,
    _estimate_text_spoken,
    _text_for_estimation_timeline,
    estimate_and_notify_interruption,
)
from easycat.tts.input import TTSInput

# ── Pauses in SSML take time too ─────────────────────────────────

_PAUSE = "\ue000"


def _timeline(ssml: str) -> str:
    return _text_for_estimation_timeline(TTSInput(text=f"<speak>{ssml}</speak>", format="ssml"))


@pytest.mark.parametrize(
    ("break_tag", "pauses"),
    [
        ('<break time="500ms"/>', 7),
        ("<break time='500ms'/>", 7),
        ('<break time="0.5s"/>', 7),
        # However long the break says it is.
        ('<break time="3600s"/>', 140),
        ('<break time="99999999s"/>', 140),
        ('<break time="99999999ms"/>', 140),
    ],
)
def test_a_break_counts_like_some_characters(break_tag: str, pauses: int) -> None:
    timeline = _timeline(f"Hello{break_tag}world")

    assert timeline == "Hello" + _PAUSE * pauses + "world"
    assert _cleanup_estimation_text(timeline) == "Helloworld"


def test_less_text_is_heard_when_there_is_a_pause_in_it() -> None:
    with_pause = _estimate_text_spoken([("AB" + _PAUSE * 10 + "CD", 1000, True)], 500)
    plain = _estimate_text_spoken([("ABCD", 1000, True)], 500)
    assert len(with_pause.replace(_PAUSE, "")) <= len(plain)


# ── From bytes to text ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("chunks", "heard_bytes", "text"),
    [
        ([], 0, ""),
        ([], 100, ""),
        ([("Hello.", 320, True)], 0, ""),
        ([("Hello.", 320, True)], -10, ""),
        ([("Hello. ", 320, True), ("How are you?", 640, True)], 960, "Hello. How are you?"),
        ([("Hello. ", 320, True), ("How are you?", 640, True)], 9999, "Hello. How are you?"),
        # Part of a chunk: that share of its characters, cut at the last whole word.
        ([("Hello world.", 1000, True)], 500, "Hello "),
        ([("Alpha bravo charlie", 1000, True)], 700, "Alpha bravo "),
        (
            [("First sentence. ", 400, True), ("Second sentence.", 400, True)],
            600,
            "First sentence. Second ",
        ),
        # A single long word is cut inside.
        ([("supercalifragilistic", 1000, True)], 300, "superc"),
        # A chunk without audio was cancelled before it made a sound.
        (
            [("First. ", 320, True), ("Never spoken.", 0, True), ("Third.", 320, True)],
            640,
            "First. Third.",
        ),
        ([("a", 0, True), ("b", 0, True)], 100, ""),
    ],
)
def test_text_that_was_heard(
    chunks: list[tuple[str, int, bool]], heard_bytes: int, text: str
) -> None:
    assert _estimate_text_spoken([TtsChunk(*chunk) for chunk in chunks], heard_bytes) == text


@pytest.mark.parametrize(
    ("chunks", "heard_bytes", "delivered"),
    [
        ([], 960, False),
        ([("Hello. ", 320, True), ("How are you?", 640, True)], 959, False),
        ([("Hello. ", 320, True), ("How are you?", 640, True)], 960, True),
        ([("Hello. ", 320, True), ("How are you?", 640, True)], 9999, True),
        # Chunks without audio do not count.
        ([("First.", 320, True), ("Silent", 0, True), ("Oops", -20, True)], 319, False),
        ([("First.", 320, True), ("Silent", 0, True), ("Oops", -20, True)], 320, True),
        ([("", 0, True)], 0, True),
        # More audio may come from a synthesis that has not finished.
        ([("Hello", 320, False)], 320, False),
    ],
)
def test_whether_all_audio_was_heard(
    chunks: list[tuple[str, int, bool]], heard_bytes: int, delivered: bool
) -> None:
    assert (
        _all_tts_audio_delivered([TtsChunk(*chunk) for chunk in chunks], heard_bytes) is delivered
    )


# ── From send times and acknowledgements to bytes ────────────────


@pytest.mark.parametrize(
    ("send_log", "cutoff", "heard"),
    [
        ([(1.0, 100, 10.0), (1.2, 150, 10.0), (1.4, 50, 10.0)], None, 300),
        ([(1.0, 100, 10.0), (1.2, 150, 10.0), (1.4, 50, 10.0)], 1.2, 100),
        ([(1.0, 100, 10.0), (1.2, -10, 10.0), (1.3, 20, 10.0)], 2.0, 120),
        # A quarter of a chunk of 20 ms, cut to whole samples.
        ([(1.0, 100, 20.0)], 1.005, 24),
        # The second chunk was sent at once, but plays after the first.
        ([(1.0, 100, 1000.0), (1.01, 100, 1000.0)], 1.5, 50),
    ],
)
def test_bytes_that_had_time_to_play(
    send_log: list[tuple[float, int, float]], cutoff: float | None, heard: int
) -> None:
    assert _audio_bytes_likely_heard(send_log, cutoff) == heard


@pytest.mark.parametrize("send_log", [[], [(1.1, 100, 1000.0)]])
def test_bytes_that_left_the_log_still_count(send_log: list[tuple[float, int, float]]) -> None:
    heard = _audio_bytes_likely_heard(
        send_log,
        1.5,
        send_log_base_bytes=100,
        send_log_base_playout_start=1.0,
        send_log_base_playout_cursor=2.0,
    )

    assert heard == 50


def test_acknowledged_bytes_count_up_to_the_cutoff() -> None:
    playback_ack_log = [(1.0, 120), (1.2, 220), (1.4, 320)]
    assert _audio_bytes_acknowledged(playback_ack_log, 1.2) == 220
    assert _audio_bytes_acknowledged(playback_ack_log, None) == 320


@pytest.mark.parametrize(
    ("ack", "ack_tail_cap_ms", "heard"),
    [
        pytest.param((1.7, 70), 500, 70, id="fresh"),
        pytest.param((1.0, 20), 500, 70, id="stale-allows-500-ms-more"),
        pytest.param((1.0, 20), 0, 20, id="stale-allows-nothing-more"),
    ],
)
def test_an_acknowledgement_limits_the_guess(
    ack: tuple[float, int], ack_tail_cap_ms: int, heard: int
) -> None:
    """100 bytes play in a second and the cutoff is after 0.8 of it, so the guess is 80."""
    assert (
        _audio_bytes_likely_heard_hybrid(
            [(1.0, 100, 1000.0)],
            [ack],
            1.8,
            ack_stale_ms=500,
            ack_tail_cap_ms=ack_tail_cap_ms,
        )
        == heard
    )


# ── A turn that sends more chunks than its log holds ─────────────


@pytest.fixture
def long_turn(monkeypatch: pytest.MonkeyPatch) -> TurnContext:
    """A turn that has sent one chunk of one byte more than its log keeps."""
    now = 100.0

    def monotonic() -> float:
        nonlocal now
        now += 0.001
        return now

    monkeypatch.setattr("easycat.session._turn_context.time.monotonic", monotonic)
    turn = TurnContext("long-turn", CancelToken())
    for _ in range(TURN_AUDIO_LOG_MAXLEN + 1):
        turn.record_audio_sent(1, 1.0)
    return turn


def test_a_full_log_forgets_no_bytes(long_turn: TurnContext) -> None:
    assert len(long_turn.audio_send_log) == TURN_AUDIO_LOG_MAXLEN
    assert long_turn.audio_send_log_base_bytes == 1
    assert long_turn.audio_send_log_base_playout_start is not None
    assert long_turn.audio_bytes_sent == TURN_AUDIO_LOG_MAXLEN + 1

    heard = _audio_bytes_likely_heard_hybrid(
        list(long_turn.audio_send_log),
        [],
        None,
        ack_stale_ms=500,
        ack_tail_cap_ms=500,
        send_log_base_bytes=long_turn.audio_send_log_base_bytes,
        send_log_base_playout_start=long_turn.audio_send_log_base_playout_start,
        send_log_base_playout_cursor=long_turn.audio_send_log_base_playout_cursor,
    )

    assert heard == TURN_AUDIO_LOG_MAXLEN + 1


def test_a_long_reply_that_was_heard_in_full_is_not_corrected(long_turn: TurnContext) -> None:
    class Agent:
        def __init__(self) -> None:
            self.interruptions: list[str] = []

        def apply_interruption(self, delivered_text: str, **_: object) -> None:
            self.interruptions.append(delivered_text)

    agent = Agent()
    result = estimate_and_notify_interruption(
        agent,
        None,
        long_turn,
        [TtsChunk("complete response", TURN_AUDIO_LOG_MAXLEN + 1, True)],
        tts_playback_started=True,
        interrupted=True,
        interruption_mode="truncate",
        latency_compensation_ms=0,
        ack_stale_ms=500,
        ack_tail_cap_ms=500,
    )

    assert result is None
    assert agent.interruptions == []
