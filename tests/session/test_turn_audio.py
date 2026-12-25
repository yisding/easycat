"""A turn holds the audio from before the VAD noticed speech, and no more than it may."""

from __future__ import annotations

import pytest

from easycat.session.turn_manager import TurnMode
from tests.session._turns import Turns, frame


async def test_a_turn_begins_with_the_last_audio_before_it() -> None:
    turns = Turns(pre_roll_ms=100)
    before = [frame(mark) for mark in range(10)]
    during = [frame(mark) for mark in range(10, 15)]

    for chunk in before:
        turns.manager.on_audio_frame(chunk)
    await turns.caller_speaks()
    assert turns.manager.turn_audio == before[-5:]

    for chunk in during:
        turns.manager.on_audio_frame(chunk)
    assert turns.manager.turn_audio == before[-5:] + during


@pytest.mark.parametrize("mode", [TurnMode.VAD, TurnMode.PUSH_TO_TALK])
async def test_a_turn_does_not_begin_with_the_end_of_the_last_one(mode: TurnMode) -> None:
    """The pre-roll takes every frame, also those of a turn, which the STT has heard."""
    turns = Turns(mode=mode, end_of_turn_silence_ms=0, pre_roll_ms=450)

    async def speak() -> None:
        await (
            turns.manager.start_turn() if mode is TurnMode.PUSH_TO_TALK else turns.caller_speaks()
        )

    await speak()
    for _ in range(10):
        turns.manager.on_audio_frame(frame(1))
    await turns.manager.end_turn()
    assert turns.state == "processing"

    await speak()

    assert turns.state == "user_speaking"
    assert turns.manager.turn_audio == []


async def test_a_long_turn_keeps_its_last_audio() -> None:
    turns = Turns(max_turn_audio_ms=60)
    chunks = [frame(mark) for mark in range(10)]

    await turns.caller_speaks()
    for chunk in chunks:
        turns.manager.on_audio_frame(chunk)

    assert turns.manager.turn_audio == chunks[-3:]


async def test_the_number_of_chunks_is_limited_too() -> None:
    """A client can send frames that are so short that a time limit allows too many."""
    turns = Turns(pre_roll_ms=300, max_pre_roll_chunks=4, max_turn_audio_chunks=6)
    chunks = [frame(mark, n_bytes=2) for mark in range(20)]

    for chunk in chunks[:10]:
        turns.manager.on_audio_frame(chunk)
    await turns.caller_speaks()
    assert turns.manager.turn_audio == chunks[6:10]

    for chunk in chunks[10:]:
        turns.manager.on_audio_frame(chunk)
    assert turns.manager.turn_audio == chunks[-6:]


async def test_a_chunk_without_audio_is_not_kept() -> None:
    turns = Turns()

    turns.manager.on_audio_frame(frame(n_bytes=0))
    await turns.caller_speaks()
    turns.manager.on_audio_frame(frame(n_bytes=0))

    assert turns.manager.turn_audio == []
