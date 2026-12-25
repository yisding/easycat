"""The states of a turn, and what moves from one to the next.

When a turn ends is in ``test_end_of_turn.py``, and what it holds in ``test_turn_audio.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from easycat.cancel import CancelToken
from easycat.events import (
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Interruption,
    TurnEnded,
    TurnStarted,
)
from easycat.session.turn_manager import TurnMode
from tests.session._turns import Turns


async def test_one_turn_goes_through_every_state() -> None:
    turns = Turns(end_of_turn_silence_ms=0)
    assert turns.state == "idle"

    await turns.caller_says_something()
    await turns.manager.bot_started_speaking()
    await turns.manager.bot_stopped_speaking()

    assert turns.steps == [
        ("idle", "user_speaking", "vad_speech_start"),
        ("user_speaking", "user_paused", "vad_silence"),
        ("user_paused", "processing", "silence_timeout"),
        ("processing", "bot_speaking", "bot_started"),
        ("bot_speaking", "idle", "bot_done"),
    ]
    assert [type(event) for event in turns.events] == [
        TurnStarted,
        TurnEnded,
        BotStartedSpeaking,
        BotStoppedSpeaking,
    ]


async def test_push_to_talk_listens_to_the_button_only() -> None:
    turns = Turns(mode=TurnMode.PUSH_TO_TALK)

    await turns.caller_speaks()
    assert turns.steps == []

    await turns.manager.start_turn()
    await turns.caller_pauses()
    await turns.manager.end_turn()

    assert turns.steps == [
        ("idle", "user_speaking", "manual_start"),
        ("user_speaking", "processing", "manual_end"),
    ]


async def test_a_pause_can_be_ended_by_hand() -> None:
    turns = Turns()
    await turns.caller_speaks()
    await turns.caller_pauses()

    await turns.manager.end_turn()

    assert turns.steps[-1] == ("user_paused", "processing", "manual_end")
    assert turns.count(TurnEnded) == 1


@pytest.mark.parametrize(
    ("speaking", "call"),
    [
        (False, Turns.caller_pauses),
        (False, lambda turns: turns.manager.end_turn()),
        (False, lambda turns: turns.manager.bot_stopped_speaking()),
        (True, lambda turns: turns.manager.start_turn()),
    ],
    ids=["pause-while-idle", "end-while-idle", "bot-stops-while-idle", "start-while-speaking"],
)
async def test_what_does_not_fit_the_state_is_ignored(
    speaking: bool, call: Callable[[Turns], Awaitable[object]]
) -> None:
    turns = Turns()
    if speaking:
        await turns.caller_speaks()
    before = (turns.state, list(turns.steps), list(turns.events))

    await call(turns)

    assert (turns.state, turns.steps, turns.events) == before


async def test_each_turn_has_an_id_and_a_token_of_its_own() -> None:
    turns = Turns(end_of_turn_silence_ms=0)
    tokens = []

    for _ in range(2):
        await turns.caller_says_something()
        tokens.append(turns.manager.cancel_token)
        await turns.manager.bot_started_speaking()
        await turns.manager.bot_stopped_speaking()

    first, second = (event.turn_id for event in turns.events if isinstance(event, TurnStarted))
    assert first is not None and second is not None
    assert first.startswith("turn-0001-")
    assert second.startswith("turn-0002-")
    assert tokens[0] is not tokens[1]
    assert not any(token is None or token.is_cancelled for token in tokens)


# ── The caller interrupts ────────────────────────────────────────


@pytest.mark.parametrize("bot_speaks", [False, True], ids=["agent-thinks", "bot-speaks"])
@pytest.mark.parametrize("by_hand", [False, True], ids=["vad", "button"])
async def test_an_interruption_cancels_the_turn_and_starts_the_next(
    by_hand: bool, bot_speaks: bool
) -> None:
    turns = Turns(end_of_turn_silence_ms=0)
    await turns.caller_says_something()
    if bot_speaks:
        await turns.manager.bot_started_speaking()
    interrupted = turns.manager.cancel_token
    assert interrupted is not None and not interrupted.is_cancelled

    await (turns.manager.start_turn() if by_hand else turns.caller_speaks())

    assert interrupted.is_cancelled
    state = "bot_speaking" if bot_speaks else "processing"
    assert turns.steps[-1] == (state, "user_speaking", "barge_in")
    assert [type(event) for event in turns.events[-2:]] == [Interruption, TurnStarted]
    token = turns.manager.cancel_token
    assert token is not None and token is not interrupted and not token.is_cancelled


async def test_the_vad_and_the_button_start_one_turn_together() -> None:
    turns = Turns()
    cutting, cut = asyncio.Event(), asyncio.Event()

    async def cut_off_slowly() -> None:
        cutting.set()
        await cut.wait()
        await turns.cut_off_the_bot()

    turns.manager.set_cancel_callback(cut_off_slowly)
    await turns.manager.bot_started_speaking()

    by_vad = asyncio.create_task(turns.caller_speaks())
    await asyncio.wait_for(cutting.wait(), timeout=1)
    by_hand = asyncio.create_task(turns.manager.start_turn())
    await asyncio.sleep(0)
    cut.set()
    await asyncio.wait_for(asyncio.gather(by_vad, by_hand), timeout=1)

    assert turns.state == "user_speaking"
    assert turns.count(Interruption) == 1
    assert turns.count(TurnStarted) == 1


async def test_a_turn_from_idle_cancels_nothing() -> None:
    """Whoever still holds the last token may finish with it."""
    turns = Turns()
    last = CancelToken()
    turns.manager._cancel_token = last

    await turns.manager.start_turn()

    assert turns.manager.cancel_token is not last
    assert not last.is_cancelled


# ── Reset and shutdown ───────────────────────────────────────────


@pytest.mark.parametrize("preserve_token", [False, True])
async def test_reset_cancels_the_token_unless_told_not_to(preserve_token: bool) -> None:
    turns = Turns()
    await turns.caller_speaks()
    token = turns.manager.cancel_token
    assert token is not None

    turns.manager.reset(preserve_token=preserve_token)

    assert turns.state == "idle"
    assert turns.manager.turn_audio == []
    assert turns.manager.cancel_token is None
    assert token.is_cancelled is not preserve_token


async def test_shutdown_ends_a_pause_and_lets_no_turn_begin() -> None:
    turns = Turns(end_of_turn_silence_ms=5000)
    await turns.caller_speaks()
    await turns.caller_pauses()
    timer = turns.manager._silence_timer_task
    assert timer is not None

    await turns.manager.shutdown()

    assert timer.cancelled()
    assert turns.state == "idle"
    before = list(turns.events)
    await turns.caller_speaks()
    await turns.manager.start_turn()
    await turns.manager.end_turn()
    with pytest.raises(RuntimeError, match="shutting down"):
        turns.manager.begin_application_turn("late", CancelToken())
    assert turns.state == "idle"
    assert turns.manager.cancel_token is None
    assert turns.events == before


async def test_the_bot_cancels_a_timer_that_is_left_over() -> None:
    turns = Turns()
    left_over = asyncio.create_task(asyncio.sleep(10))
    turns.manager._silence_timer_task = left_over

    await turns.manager.bot_started_speaking()
    await asyncio.sleep(0)

    assert left_over.cancelled()
    assert turns.manager._silence_timer_task is None
