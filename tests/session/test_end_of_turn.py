"""A turn ends when the caller has been silent for long enough, or when a model says so.

``tests/smart_turn/test_endpoint_detection.py`` has the rest about the model.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock

import pytest

from easycat.audio.format import AudioChunk
from easycat.events import BotStartedSpeaking, EventBus, TurnEnded, TurnStarted
from easycat.smart_turn import SmartTurnResult
from easycat.vad.base import _VADBase
from easycat.vad.factory import VADConfig
from tests.session._turns import Turns, frame


class _SureDetector:
    async def detect(self, _audio: list[AudioChunk]) -> SmartTurnResult:
        return SmartTurnResult(prediction=1, probability=0.9)


@pytest.mark.parametrize(
    ("ended_by", "reason"),
    [
        ("the caller", "manual_end"),
        ("silence", "silence_timeout"),
        ("a model", "smart_turn_complete"),
    ],
)
async def test_a_turn_ends_once_and_the_journal_says_why(ended_by: str, reason: str) -> None:
    turns = Turns(
        end_of_turn_silence_ms=0,
        endpoint_detector=_SureDetector() if ended_by == "a model" else None,
    )

    await turns.caller_speaks()
    turns.manager.on_audio_frame(frame())
    if ended_by == "the caller":
        await turns.manager.end_turn()
    else:
        await turns.caller_pauses()
        await turns.wait_for_the_end_of_the_turn()

    assert turns.steps[-1] == (
        "user_speaking" if ended_by == "the caller" else "user_paused",
        "processing",
        reason,
    )
    started, ended = turns.events
    assert isinstance(started, TurnStarted)
    assert isinstance(ended, TurnEnded)
    assert started.session_id == ended.session_id == "session"
    assert started.turn_id == ended.turn_id


async def test_a_caller_who_goes_on_does_not_end_the_turn() -> None:
    turns = Turns(end_of_turn_silence_ms=30)

    await turns.caller_speaks()
    await turns.caller_pauses()
    await turns.caller_speaks()
    await asyncio.sleep(0.06)

    assert turns.state == "user_speaking"
    assert turns.count(TurnStarted) == 1
    assert turns.count(TurnEnded) == 0


async def test_the_turn_goes_on_once_the_vad_is_sure_of_speech() -> None:
    turns = Turns(end_of_turn_silence_ms=60_000)
    defaults, vad = VADConfig(), _VADBase()
    vad.configure(
        min_speech_duration_ms=defaults.min_speech_duration_ms,
        min_silence_duration_ms=defaults.min_silence_duration_ms,
    )

    async def hear(probability: float, *seconds: float) -> None:
        for second in seconds:
            for event in vad._evaluate_speech(probability, second):
                await turns.manager.on_vad_event(event)

    await hear(1.0, 0.000, 0.251)
    assert turns.state == "user_speaking"
    await hear(0.0, 0.300, 0.351)
    assert turns.state == "user_paused"

    await hear(1.0, 0.400, 0.500)  # Too short to be sure.
    assert turns.state == "user_paused"
    timer = turns.manager._silence_timer_task
    assert timer is not None

    await hear(1.0, 0.651)
    assert turns.state == "user_speaking"
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(timer, timeout=1)


async def test_the_bot_waits_for_the_end_of_a_pause() -> None:
    turns = Turns(end_of_turn_silence_ms=20)
    await turns.caller_speaks()
    await turns.caller_pauses()

    await turns.manager.bot_started_speaking()

    assert turns.state == "user_paused"
    assert turns.count(BotStartedSpeaking) == 0
    await turns.wait_for_the_end_of_the_turn()
    assert turns.state == "processing"


# ── Handlers of TurnEnded, which run in the timer ────────────────


async def test_the_bot_may_start_to_speak_in_a_handler_of_the_end() -> None:
    """The manager cancels its timer when the bot speaks, but not when it runs in it."""
    turns = Turns(end_of_turn_silence_ms=0)
    order: list[str] = []

    async def start_the_bot(_event: TurnEnded) -> None:
        assert asyncio.current_task() is turns.manager._silence_timer_task
        await turns.manager.bot_started_speaking()
        order.append("first handler")

    turns.bus.subscribe(TurnEnded, start_the_bot)
    turns.bus.subscribe(TurnEnded, lambda _event: order.append("second handler"))
    turns.bus.subscribe(BotStartedSpeaking, lambda _event: order.append("bot started"))

    await turns.caller_says_something()

    assert order == ["bot started", "first handler", "second handler"]
    assert turns.state == "bot_speaking"


async def test_a_handler_that_fails_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    turns = Turns(EventBus(handler_error_policy="raise"), end_of_turn_silence_ms=0)

    async def fail(_event: TurnEnded) -> None:
        raise RuntimeError("turn handler failed")

    turns.bus.subscribe(TurnEnded, fail)

    with (
        caplog.at_level(logging.ERROR, logger="easycat._internal.task_scope"),
        pytest.raises(RuntimeError, match="turn handler failed"),
    ):
        await turns.caller_says_something()

    assert "Background task failed" in caplog.text


# ── A transcript that ends a sentence ────────────────────────────


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        *(
            (text, "punctuated_silence_timeout")
            for text in ("Done.", 'Done."', "Done!", "ok!!", "終わり。", "終わり．")
        ),
        *(
            (text, "silence_timeout")
            for text in (
                "still thinking",
                # Two full stops or more trail off.
                *("Wait...", "Wait…", 'Wait..."', "Wait..", 'Wait.."', "Wait....", "Wait…."),
                *("I was thinking..", "待って．．", "終わり。。"),
            )
        ),
    ],
)
async def test_the_end_of_a_sentence_ends_the_turn_sooner(text: str, reason: str) -> None:
    turns = Turns(end_of_turn_silence_ms=30, punctuated_end_of_turn_silence_ms=1)
    await turns.caller_speaks()
    await turns.caller_pauses()

    turns.manager.on_stt_final(text, pause=turns.manager.capture_pause())
    await turns.wait_for_the_end_of_the_turn()

    assert turns.steps[-1] == ("user_paused", "processing", reason)


async def test_a_sentence_from_before_the_pause_does_not_count() -> None:
    turns = Turns(end_of_turn_silence_ms=30, punctuated_end_of_turn_silence_ms=1)
    await turns.caller_speaks()
    await turns.caller_pauses()
    earlier_pause = turns.manager.capture_pause()
    turns.manager.on_stt_final("Old segment.", pause=earlier_pause)
    await turns.caller_speaks()

    turns.manager.on_stt_final("Old segment.", pause=earlier_pause)
    await turns.caller_pauses()
    turns.manager.on_stt_final("Old segment.", pause=earlier_pause)
    await turns.wait_for_the_end_of_the_turn()

    assert turns.steps[-1][-1] == "silence_timeout"


async def test_a_late_transcript_does_not_make_the_pause_longer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shorter wait counts from the start of the pause, and is over by then."""
    turns = Turns(end_of_turn_silence_ms=500, punctuated_end_of_turn_silence_ms=100)
    manager = turns.manager
    await turns.caller_speaks()
    await turns.caller_pauses()
    timer, paused_at = manager._silence_timer_task, manager._silence_start_time
    assert timer is not None and paused_at is not None
    timer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await timer
    manager.on_stt_final("Complete.", pause=manager.capture_pause())

    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr("easycat.session.turn_manager.time.monotonic", lambda: paused_at + 0.2)

    assert await manager._wait_for_fixed_endpoint() is True
    sleep.assert_not_awaited()


@pytest.mark.parametrize("punctuated_ms", [100, None])
async def test_the_wait_is_never_longer_because_of_a_sentence(
    punctuated_ms: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = Turns(end_of_turn_silence_ms=100, punctuated_end_of_turn_silence_ms=punctuated_ms)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    assert await turns.manager._wait_for_fixed_endpoint() is False
    sleep.assert_awaited_once_with(0.1)


# ── A model that does not stop when it is cancelled ──────────────


class _StubbornDetector:
    """Says "not done", but only when it is released, also after it was cancelled."""

    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release = asyncio.Event()

    async def detect(self, _audio: list[AudioChunk]) -> SmartTurnResult:
        self.calls += 1
        self.started.set()
        release = self.release
        try:
            await release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            await asyncio.wait_for(release.wait(), timeout=1)
        return SmartTurnResult(prediction=0, probability=0.0)


async def _paused_with(detector: _StubbornDetector) -> Turns:
    turns = Turns(end_of_turn_silence_ms=0, endpoint_detector=detector)
    await turns.caller_speaks()
    turns.manager.on_audio_frame(frame())
    await turns.caller_pauses()
    await detector.started.wait()
    return turns


async def test_the_answer_for_an_earlier_pause_does_not_end_this_one() -> None:
    detector = _StubbornDetector()
    turns = await _paused_with(detector)
    release_first = detector.release

    await turns.caller_speaks()
    await detector.cancelled.wait()
    detector.started, detector.release = asyncio.Event(), asyncio.Event()
    await turns.caller_pauses()
    await detector.started.wait()

    release_first.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert turns.state == "user_paused"

    detector.release.set()
    await turns.wait_for_the_end_of_the_turn()
    assert turns.state == "processing"


async def test_shutdown_waits_for_the_timer_of_an_earlier_pause() -> None:
    detector = _StubbornDetector()
    turns = await _paused_with(detector)
    replaced = turns.manager._silence_timer_task
    assert replaced is not None
    await turns.caller_speaks()
    await detector.cancelled.wait()
    assert not replaced.done()

    detector.release.set()
    await turns.manager.shutdown()

    assert replaced.done()


async def test_no_new_pause_begins_during_shutdown() -> None:
    detector = _StubbornDetector()
    turns = await _paused_with(detector)

    shutdown = asyncio.create_task(turns.manager.shutdown())
    await detector.cancelled.wait()
    await turns.caller_speaks()
    await turns.caller_pauses()
    detector.release.set()
    await shutdown

    assert detector.calls == 1
    assert turns.state == "idle"
    assert turns.manager._silence_timer_tasks == set()


async def test_shutdown_ends_when_a_timer_has_finished_already() -> None:
    turns = Turns()
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished
    turns.manager._silence_timer_tasks.add(finished)

    await asyncio.wait_for(turns.manager.shutdown(), timeout=1)
