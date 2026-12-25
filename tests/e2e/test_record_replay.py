"""A bundle holds a whole conversation, and its audio byte for byte."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from easycat import DebugConfig, Session, TurnTakingConfig
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.bundles.bundle import RunBundle
from easycat.bundles.replay import ReplayError
from easycat.events import BotStoppedSpeaking, TTSEvent, TTSEventType
from tests._fakes import FakeSTT, FakeTTS
from tests._sessions import make_session, make_text_session
from tests.session._session_streaming_helpers import HeldOpenTransport

_REPLY = "Hello world. This is the second sentence of a long reply. And a third one."

# No two are alike, so that a lost or a swapped chunk shows.
_SAID = [
    AudioChunk(data=bytes([number]) + b"\x77\x88" * 159 + b"\x00", format=PCM16_MONO_16K)
    for number in (1, 2, 3)
]


class _LongReplyAgent:
    async def run(self, text: str) -> str:
        return _REPLY


class _NumberedTTS(FakeTTS):
    """Speaks two chunks for each piece of text, and never the same one twice."""

    async def synthesize(self, payload: object) -> AsyncIterator[TTSEvent]:
        async for _ in super().synthesize(payload):  # type: ignore[arg-type]
            for half in (1, 2):
                data = bytes([len(self.synthesized_texts), half]) * 160
                yield TTSEvent(
                    type=TTSEventType.AUDIO, audio=AudioChunk(data=data, format=PCM16_MONO_16K)
                )


class _ListeningSTT(FakeSTT):
    def __init__(self) -> None:
        super().__init__()
        self.heard: list[bytes] = []

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.heard.append(chunk.data)


@dataclass
class _Call:
    transport: HeldOpenTransport = field(default_factory=lambda: HeldOpenTransport(_SAID))
    stt: _ListeningSTT = field(default_factory=_ListeningSTT)
    tts: _NumberedTTS = field(default_factory=_NumberedTTS)

    async def hold(self, folder: Path) -> RunBundle:
        """Hold one call of one turn, and return its bundle."""
        session = make_session(
            self.transport,
            agent=_LongReplyAgent,
            stt=self.stt,
            tts=self.tts,
            turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
            debug=DebugConfig(level="full", data_dir=folder),
        )
        replied = asyncio.Event()
        session.on(BotStoppedSpeaking, lambda _event: replied.set())
        async with session, asyncio.timeout(5):
            await replied.wait()
        return _save_and_load(session, folder)


def _save_and_load(session: Session, folder: Path) -> RunBundle:
    path = folder / "conversation.zip"
    session.export_debug_bundle(path)
    return RunBundle.load(path)


async def test_a_bundle_of_a_text_conversation_holds_every_record(tmp_path: Path) -> None:
    session = make_text_session(debug=DebugConfig(level="full", data_dir=tmp_path))
    for number in range(3):
        await session.send_text(f"t{number}")
    live = session.journal.read()

    bundle = _save_and_load(session, tmp_path)
    await session.stop()

    records = list(bundle.records())
    assert [record["sequence"] for record in records] == [record.sequence for record in live]
    refs = {record.get(key) for record in records for key in ("input_ref", "output_ref")}
    assert refs - {None} <= bundle.artifact_index.keys()

    turn_ids = {record["turn_id"] for record in records if record.get("turn_id")}
    assert len(turn_ids) == 3
    for turn_id in turn_ids:
        names = {record["name"] for record in bundle.filter_by_turn(turn_id)}
        assert {"turn_started", "turn_ended"} <= names


async def test_a_call_can_be_heard_again(tmp_path: Path) -> None:
    call = _Call()
    bundle = await call.hold(tmp_path)

    replayed = bundle.replay_audio()

    pieces = len(call.tts.synthesized_texts)
    assert pieces > 1, "the reply should be spoken in several pieces"
    assert [chunk.data for chunk in replayed] == [chunk.data for chunk in call.transport.sent]
    assert len({chunk.data for chunk in replayed}) == 2 * pieces
    for chunk in replayed:
        assert (chunk.sample_rate, chunk.channels, chunk.sample_width, chunk.encoding) == (
            PCM16_MONO_16K.sample_rate,
            PCM16_MONO_16K.channels,
            PCM16_MONO_16K.sample_width,
            PCM16_MONO_16K.encoding,
        )

    (turn_id,) = {chunk.turn_id for chunk in replayed}
    assert turn_id is not None
    assert bundle.replay_audio(turn_id=turn_id) == replayed

    steps = bundle.replay(stages=["tts"])
    assert "".join(step.data["input"] for step in steps if step.name == "stage_start") == _REPLY


async def test_what_the_caller_said_can_go_to_another_stt(tmp_path: Path) -> None:
    call = _Call()
    bundle = await call.hold(tmp_path)

    assert call.stt.heard
    assert [chunk.data for chunk in bundle.replay_stt_audio()] == call.stt.heard


async def test_audio_that_is_missing_from_a_bundle_is_an_error(tmp_path: Path) -> None:
    """A shorter recording would look like a bot that said less."""
    bundle = await _Call().hold(tmp_path)
    frame = next(record for record in bundle.records() if record["name"] == "tts_frame")
    del bundle.artifact_blobs[frame["output_ref"]]

    with pytest.raises(ReplayError):
        bundle.replay_audio()


@pytest.mark.integration_live
@pytest.mark.provider_openai
@pytest.mark.skipif(
    not os.environ.get("OPENAI_API_KEY"),
    reason="live OpenAI integration requires OPENAI_API_KEY",
)
@pytest.mark.surface_agent
async def test_a_bundle_holds_every_record_of_a_live_openai_agent(tmp_path: Path) -> None:
    agents = pytest.importorskip("agents")
    agent = agents.Agent(
        name="replay-smoke",
        instructions="Reply with a single short word.",
        model="gpt-4.1-mini",
    )
    session = make_text_session(agent, debug=DebugConfig(level="full", data_dir=tmp_path))
    for prompt in ("ping", "again"):
        assert await session.send_text(prompt)
    live = session.journal.read()

    bundle = _save_and_load(session, tmp_path)
    await session.stop()

    assert live
    assert len(bundle.replay()) == len(list(bundle.records())) == len(live)
