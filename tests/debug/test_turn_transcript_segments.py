"""A turn's user transcript must cover every STT segment of the turn.

With STT providers that support segment commits, a VAD pause commits a segment,
so one user turn with a mid-sentence pause emits several ``STTFinal`` events
and journals one ``stt_final`` record per segment.

The agent is given all of them joined together, but ``extract_turn_transcripts``
overwrites ``user`` on each record and keeps only the last segment. The
debugger's Transcript view and ``easycat diff`` both use that projection.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.audio_format import AudioChunk
from easycat.debug._serialize import record_to_dict
from easycat.debug._turn_diff import diff_bundles
from easycat.debug._turn_timeline import extract_turn_transcripts
from easycat.events import AgentFinal, Event, STTFinal, VADStartSpeaking, VADStopSpeaking
from easycat.runtime import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.turn_manager import TurnManagerConfig
from tests._fakes import FakeTransport, FakeVAD
from tests.session._session_core_helpers import SegmentingSTT, _full_config, _make_chunk

_last_segment_only = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="extract_turn_transcripts keeps only the last stt_final of a turn",
)


class _RecordingAgent:
    def __init__(self) -> None:
        self.inputs: list[str] = []

    async def run(self, text: str) -> str:
        self.inputs.append(text)
        return "Done."


class _QueueTransport(FakeTransport):
    """Transport whose microphone audio is fed by the test."""

    def __init__(self) -> None:
        super().__init__()
        self.mic: asyncio.Queue[AudioChunk] = asyncio.Queue()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        while True:
            yield await self.mic.get()


class _AlternatingVAD(FakeVAD):
    """Report speech start and speech stop on alternating chunks."""

    def __init__(self) -> None:
        super().__init__()
        self._speaking = False

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        self._speaking = not self._speaking
        yield VADStartSpeaking() if self._speaking else VADStopSpeaking()


async def _run_turn(segments: list[str]) -> tuple[list[str], list[dict[str, Any]]]:
    """Speak *segments* as one user turn, pausing briefly between them.

    Returns the inputs the agent received and the journaled records.
    """
    transport = _QueueTransport()
    agent = _RecordingAgent()
    journal = InMemoryRingBuffer()
    session = Session(
        _full_config(
            transport=transport,
            vad=_AlternatingVAD(),
            stt=SegmentingSTT(segments),
            agent=agent,
            journal=journal,
            turn_manager_config=TurnManagerConfig(end_of_turn_silence_ms=300),
        )
    )
    finals: asyncio.Queue[STTFinal] = asyncio.Queue()
    replied = asyncio.Event()
    session.event_bus.subscribe(STTFinal, finals.put_nowait)
    session.event_bus.subscribe(AgentFinal, lambda _event: replied.set())

    async with asyncio.timeout(10), session:
        for _ in range(len(segments)):
            transport.mic.put_nowait(_make_chunk())  # speech starts
            transport.mic.put_nowait(_make_chunk())  # speech pauses
            await finals.get()
        await replied.wait()

    return agent.inputs, [record_to_dict(record) for record in journal.read()]


def _user_transcripts(records: list[dict[str, Any]]) -> list[str]:
    """Return the non-empty user transcripts, one per turn the user spoke in."""
    return [entry["user"] for entry in extract_turn_transcripts(records) if entry["user"]]


def _segment_records(*segments: str) -> list[dict[str, Any]]:
    """Minimal subset of the STT records journaled for a turn of *segments*."""
    records: list[dict[str, Any]] = []
    for index, text in enumerate(segments, start=1):
        joined = " ".join(segments[:index])
        for name, data in (
            ("stt_segment_final", {"segment_index": index, "transcript_text": joined}),
            ("stt_final", {}),
        ):
            records.append(
                {
                    "sequence": len(records) + 1,
                    "name": name,
                    "turn_id": "t1",
                    "data": {"text": text, **data},
                    "timing": {"wall_ns": len(records) + 1},
                }
            )
    return records


@_last_segment_only
async def test_transcript_matches_what_the_agent_heard_after_a_mid_turn_pause() -> None:
    agent_inputs, records = await _run_turn(["book a table", "for four people"])
    # Setup guards raise RuntimeError so they cannot satisfy the strict xfail.
    if agent_inputs != ["book a table for four people"]:
        raise RuntimeError(f"expected one two-segment turn, agent got {agent_inputs!r}")

    assert _user_transcripts(records) == ["book a table for four people"]


async def test_transcript_matches_what_the_agent_heard_without_a_pause() -> None:
    agent_inputs, records = await _run_turn(["book a table"])

    assert agent_inputs == ["book a table"]
    assert _user_transcripts(records) == ["book a table"]


@_last_segment_only
def test_transcript_joins_every_segment_in_order() -> None:
    assert _user_transcripts(_segment_records("one", "two", "three")) == ["one two three"]


@_last_segment_only
def test_diff_reports_a_change_in_an_earlier_segment() -> None:
    diff = diff_bundles(
        _segment_records("cancel my order", "please"),
        _segment_records("confirm my order", "please"),
    )

    assert diff["turns"][0]["transcript"]["changed"] is True


@_last_segment_only
def test_diff_ignores_where_the_same_words_were_split() -> None:
    diff = diff_bundles(
        _segment_records("book a table", "for four"),
        _segment_records("book a table for four"),
    )

    assert diff["turns"][0]["transcript"]["changed"] is False


def test_diff_reports_a_change_in_the_last_segment() -> None:
    diff = diff_bundles(
        _segment_records("cancel my order", "please"),
        _segment_records("cancel my order", "now"),
    )

    assert diff["turns"][0]["transcript"]["changed"] is True


def test_diff_of_identical_segmented_turns_is_unchanged() -> None:
    records = _segment_records("cancel my order", "please")

    assert diff_bundles(records, records)["turns"][0]["transcript"]["changed"] is False
