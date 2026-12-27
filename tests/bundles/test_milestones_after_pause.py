"""The latency of a turn starts when the caller has finished, also after a pause.

With an STT provider that commits a segment at a short pause, a turn in which the caller
pauses and goes on has several ``vad_stop_speaking`` and ``stt_final`` records.
``turn_milestones`` stops looking for the end of speech at the first ``stt_final``, so it
counts the rest of the caller's own sentence as waiting time.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.audio.format import AudioChunk
from easycat.bundles.issues import build_issues
from easycat.bundles.serialize import record_to_dict
from easycat.bundles.turn_diff import diff_bundles
from easycat.bundles.turn_timeline import record_wall_ns, turn_milestones
from easycat.events import BotStoppedSpeaking, Event, STTFinal, VADStartSpeaking, VADStopSpeaking
from easycat.journal.memory import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.session.turn_manager import TurnTakingConfig
from tests._fakes import FakeTransport, FakeVAD
from tests.session._session_core_helpers import SegmentingSTT, _full_config, _make_chunk

_first_segment_only = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="turn_milestones looks for the end of speech only up to the first stt_final",
)

# The caller has finished at 0 ms, and hears the first sound 900 ms later.
_ANSWERED = (
    (0, "vad_stop_speaking"),
    (100, "stt_final"),
    (500, "agent_request_started"),
    (700, "agent_delta"),
    (900, "tts_frame"),
)
# Four seconds before that, the caller paused for a moment in the middle of the sentence.
_PAUSED = (
    (-5000, "vad_start_speaking"),
    (-4000, "vad_stop_speaking"),
    (-3900, "stt_final"),
    (-3600, "vad_start_speaking"),
)
_NOT_PAUSED = ((-5000, "vad_start_speaking"),)


def _records(*moments: tuple[int, str]) -> list[dict[str, Any]]:
    return [
        {
            "sequence": sequence,
            "name": name,
            "turn_id": "t1",
            "data": {"text": "some words"} if name == "stt_final" else {},
            "timing": {"wall_ns": (10_000 + ms) * 1_000_000},
        }
        for sequence, (ms, name) in enumerate(moments, start=1)
    ]


_pause = pytest.mark.parametrize(
    "before",
    [
        pytest.param(_NOT_PAUSED, id="no-pause"),
        pytest.param(_PAUSED, id="pause", marks=_first_segment_only),
    ],
)


@_pause
def test_the_wait_starts_when_the_caller_has_finished(before: tuple[tuple[int, str], ...]) -> None:
    milestones = turn_milestones(_records(*before, *_ANSWERED))["t1"]

    assert milestones["vad_endpoint_to_stt_final_ms"] == 100.0
    assert milestones["stt_final_to_agent_request_ms"] == 400.0
    assert milestones["vad_endpoint_to_tts_first_byte_ms"] == 900.0


@_pause
def test_a_quick_answer_is_not_reported_as_slow(before: tuple[tuple[int, str], ...]) -> None:
    assert build_issues(_records(*before, *_ANSWERED))["issues"] == []


@_pause
def test_a_pause_of_the_caller_is_not_a_regression(before: tuple[tuple[int, str], ...]) -> None:
    diff = diff_bundles(
        _records(*_NOT_PAUSED, *_ANSWERED),
        _records(*before, *_ANSWERED),
    )

    assert diff["summary"]["worst_regression"] is None


class _QueueTransport(FakeTransport):
    """The test decides when the microphone delivers a chunk."""

    def __init__(self) -> None:
        super().__init__()
        self.mic: asyncio.Queue[AudioChunk] = asyncio.Queue()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        while True:
            yield await self.mic.get()


class _AlternatingVAD(FakeVAD):
    """Speech starts with one chunk and stops with the next."""

    def __init__(self) -> None:
        super().__init__()
        self._is_speaking = False

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        self._is_speaking = not self._is_speaking
        yield VADStartSpeaking() if self._is_speaking else VADStopSpeaking()


async def _record_turn(*segments: str) -> list[dict[str, Any]]:
    """Say *segments* in one turn, with a pause between them, and return its records."""
    transport = _QueueTransport()
    journal = InMemoryRingBuffer()
    session = Session(
        _full_config(
            transport=transport,
            vad=_AlternatingVAD(),
            stt=SegmentingSTT(list(segments)),
            journal=journal,
            turn_taking=TurnTakingConfig(end_of_turn_silence_ms=500),
        )
    )
    finals: asyncio.Queue[STTFinal] = asyncio.Queue()
    answered = asyncio.Event()
    session.on(STTFinal, finals.put_nowait)
    session.on(BotStoppedSpeaking, lambda _event: answered.set())
    async with asyncio.timeout(10), session:
        for _ in segments:
            transport.mic.put_nowait(_make_chunk())
            await asyncio.sleep(0.1)  # The caller speaks.
            transport.mic.put_nowait(_make_chunk())
            await finals.get()
        await answered.wait()
    return [record_to_dict(record) for record in journal.read()]


@pytest.mark.parametrize(
    "segments",
    [
        pytest.param(["book a table for four"], id="no-pause"),
        pytest.param(["book a table", "for four"], id="pause", marks=_first_segment_only),
    ],
)
async def test_a_recorded_session_is_measured_from_the_last_word(segments: list[str]) -> None:
    records = await _record_turn(*segments)
    walls: dict[str, list[int]] = {}
    for record in records:
        wall = record_wall_ns(record)
        if wall is not None:
            walls.setdefault(record["name"], []).append(wall)
    turn_ids = {r["turn_id"] for r in records if r["name"] in ("stt_final", "tts_frame")}
    # Not an AssertionError, which the xfail would accept.
    if len(turn_ids) != 1 or len(walls["vad_stop_speaking"]) != len(segments):
        raise RuntimeError(f"expected one turn of {len(segments)} segments, got {records}")

    [turn_id] = turn_ids
    waited_ms = (min(walls["tts_frame"]) - max(walls["vad_stop_speaking"])) / 1_000_000
    milestones = turn_milestones(records)[turn_id]
    assert milestones["vad_endpoint_to_tts_first_byte_ms"] == pytest.approx(waited_ms)
