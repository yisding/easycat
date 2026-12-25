"""How the endpoint detector (smart turn) decides when a turn ends."""

from __future__ import annotations

import asyncio

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import EventBus, TurnEnded, VADStartSpeaking, VADStopSpeaking
from easycat.session.turn_manager import TurnManager, TurnManagerState, TurnTakingConfig
from easycat.smart_turn import SmartTurnResult
from tests.session.test_playout_tail import _Call

_FRAME = AudioChunk(data=bytes(640), format=PCM16_MONO_16K)
_NEVER_MS = 5000
"""A silence that is longer than the test, so only the detector can end the turn."""


class _Detector:
    def __init__(self, *, complete: bool = True, delay: float = 0.0, fails: bool = False) -> None:
        self.complete = complete
        self.delay = delay
        self.fails = fails
        self.heard: list[list[AudioChunk]] = []

    async def detect(self, audio_chunks: list[AudioChunk]) -> SmartTurnResult:
        self.heard.append(list(audio_chunks))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fails:
            raise RuntimeError("the model does not load")
        return SmartTurnResult(prediction=int(self.complete), probability=0.9)


async def _user_pauses(
    detector: _Detector | None, *, silence_ms: int, frames: int = 3
) -> tuple[TurnManager, asyncio.Event]:
    """A user says something and stops. The event is set when the turn ends."""
    bus, ended = EventBus(), asyncio.Event()
    bus.subscribe(TurnEnded, lambda _event: ended.set())
    config = TurnTakingConfig(end_of_turn_silence_ms=silence_ms, endpoint_detector=detector)
    turns = TurnManager(bus, config=config)
    await turns.on_vad_event(VADStartSpeaking())
    for _ in range(frames):
        turns.on_audio_frame(_FRAME)
    await turns.on_vad_event(VADStopSpeaking())
    return turns, ended


async def test_a_complete_sentence_ends_the_turn_at_once() -> None:
    detector = _Detector()
    turns, ended = await _user_pauses(detector, silence_ms=_NEVER_MS)

    await asyncio.wait_for(ended.wait(), timeout=1)

    assert turns.state == TurnManagerState.PROCESSING
    assert detector.heard == [[_FRAME] * 3]


async def test_an_incomplete_sentence_waits_for_the_silence() -> None:
    """Also when the transcript looks complete."""
    turns, ended = await _user_pauses(_Detector(complete=False), silence_ms=100)
    turns.on_stt_final("This looks complete.", pause=turns.capture_pause())

    await asyncio.sleep(0.01)
    assert turns.state == TurnManagerState.USER_PAUSED
    assert not ended.is_set()

    await asyncio.wait_for(ended.wait(), timeout=1)
    assert turns.state == TurnManagerState.PROCESSING


@pytest.mark.parametrize(
    ("detector", "frames"),
    [
        pytest.param(None, 3, id="no detector"),
        pytest.param(_Detector(fails=True), 3, id="the detector fails"),
        pytest.param(_Detector(), 0, id="no audio"),
    ],
)
async def test_without_an_answer_the_silence_ends_the_turn(
    detector: _Detector | None, frames: int
) -> None:
    turns, ended = await _user_pauses(detector, silence_ms=50, frames=frames)

    await asyncio.sleep(0.01)
    assert not ended.is_set()
    await asyncio.wait_for(ended.wait(), timeout=1)

    assert turns.state == TurnManagerState.PROCESSING
    if frames == 0:
        assert detector is not None
        assert detector.heard == []


async def test_an_answer_counts_no_more_when_the_user_goes_on() -> None:
    detector = _Detector(delay=0.05)
    turns, ended = await _user_pauses(detector, silence_ms=_NEVER_MS)
    await asyncio.sleep(0.01)
    assert len(detector.heard) == 1

    await turns.on_vad_event(VADStartSpeaking())
    await asyncio.sleep(0.1)

    assert turns.state == TurnManagerState.USER_SPEAKING
    assert not ended.is_set()


async def test_the_journal_has_each_decision_under_its_turn() -> None:
    detector = _Detector()
    config = TurnTakingConfig(end_of_turn_silence_ms=_NEVER_MS, endpoint_detector=detector)

    async with _Call(turn_taking=config) as call:
        call.far_end.caller_speaks()
        await call.reply_sent()

        assert len(detector.heard) == 1
        records = call.session.journal.read()
        [started] = [record for record in records if record.name == "turn_started"]
        [decision] = [
            record
            for record in records
            if record.data.get("stage") == "turn" and record.name == "stage_complete"
        ]
        assert decision.turn_id == started.turn_id
        assert decision.data["prediction"] == 1
        assert decision.data["probability"] == 0.9
