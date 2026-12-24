"""Cross-workstream round-trip (AC4.23).

Captures a real session turn through the stage stack, exports a debug
bundle, reloads it in the same process, and asserts that replay
surfaces through every WS1 / WS2 / WS3 / WS4 seam:

- the bundle carries the journal and artifact blobs WS1 produced,
- ``RunBundle.load()`` rebuilds the same records without talking to a
  live Session,
- ``bundle.replay()`` walks every record, and
- ``bundle.replay_audio()`` reconstructs the outbound TTS byte stream
  byte-for-byte from the captured ``tts_frame`` records.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.bundles.bundle import RunBundle
from easycat.bundles.export import export_debug_bundle
from easycat.events import STTEvent, STTEventType, TTSEvent, TTSEventType
from easycat.journal import InMemoryRingBuffer
from easycat.journal.artifacts import InMemoryArtifactStore
from easycat.session._session import Session
from easycat.session._types import SessionConfig
from easycat.session.turn_manager import TurnManagerConfig


def _chunk(data: bytes = b"\x01\x02\x03\x04") -> AudioChunk:
    return AudioChunk(data=data, format=PCM16_MONO_16K)


class _StubTransport:
    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:  # type: ignore[override]
        if False:
            yield _chunk()

    async def send_audio(self, chunk: AudioChunk) -> bool:
        return True

    async def clear_audio(self) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return {"provider": "stub-transport"}


class _StubSTT:
    async def start_stream(self) -> None:
        pass

    async def send_audio(self, chunk: AudioChunk) -> None:
        pass

    async def commit_segment(self) -> bool:
        return False

    async def end_stream(self) -> None:
        pass

    async def events(self) -> AsyncIterator[STTEvent]:  # type: ignore[override]
        yield STTEvent(type=STTEventType.FINAL, text="hello world")


class _ScriptedTTS:
    """TTS that yields two fixed audio frames for every payload."""

    CHUNK_A = b"AAAA" * 4
    CHUNK_B = b"BBBB" * 4

    async def synthesize(self, payload: Any) -> AsyncIterator[TTSEvent]:  # type: ignore[override]
        yield TTSEvent(
            type=TTSEventType.AUDIO,
            audio=AudioChunk(data=self.CHUNK_A, format=PCM16_MONO_16K),
        )
        yield TTSEvent(
            type=TTSEventType.AUDIO,
            audio=AudioChunk(data=self.CHUNK_B, format=PCM16_MONO_16K),
        )

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass


class _EchoAgent:
    async def run(self, text: str) -> str:
        return f"reply: {text}"


def _build_session(
    agent: Any = None,
) -> tuple[Session, InMemoryRingBuffer, InMemoryArtifactStore]:
    journal = InMemoryRingBuffer(capacity=512)
    artifact_store = InMemoryArtifactStore()
    session = Session(
        SessionConfig(
            stt=_StubSTT(),
            tts=_ScriptedTTS(),
            transport=_StubTransport(),
            agent=agent if agent is not None else _EchoAgent(),
            journal=journal,
            artifact_store=artifact_store,
            turn_manager_config=TurnManagerConfig(end_of_turn_silence_ms=1),
            enable_vad=False,
        )
    )
    session._begin_turn("turn-rt")
    return session, journal, artifact_store


@pytest.mark.asyncio
async def test_ws4_cross_workstream_round_trip(tmp_path):
    """AC4.23 — capture, export, load, replay, diff."""
    session, journal, _artifact_store = _build_session()

    # Drive one complete streaming turn end-to-end.  That produces stage
    # records for STT, agent, and TTS, plus tts_frame records with
    # output_refs into the artifact store.
    await session._turn_runner.run_streaming_agent("hello", token=None)

    # Export a bundle and reload it in the same process.
    bundle_path = tmp_path / "round_trip.zip"
    export_debug_bundle(session, str(bundle_path))
    bundle = RunBundle.load(bundle_path)

    # 1) The bundle's NDJSON survives round-trip: every live record
    # shows up in the loaded journal under the same sequence.
    live_seqs = {r.sequence for r in journal.read()}
    loaded_seqs = {int(r.get("sequence") or 0) for r in bundle.records()}
    assert live_seqs and live_seqs.issubset(loaded_seqs)

    # 2) Replay walks the records end-to-end.
    assert bundle.replay(), "replay produced no frames"

    # 3) ``bundle.replay_audio`` reproduces the outbound byte stream
    # byte-for-byte.
    audio_chunks = bundle.replay_audio()
    concatenated = b"".join(chunk.data for chunk in audio_chunks)
    assert concatenated == _ScriptedTTS.CHUNK_A + _ScriptedTTS.CHUNK_B

    # 4) Manifest provider versions include the transport (which
    # implements ``version_info``) — this is the WS1 hook surviving
    # through WS4 export.
    assert "transport" in bundle.manifest.provider_versions


class _MultiSentenceAgent:
    REPLY = "Hello world. This is the second sentence of a long reply. And a third one."

    async def run(self, text: str) -> str:
        return self.REPLY


@pytest.mark.asyncio
async def test_bundle_holds_every_tts_chunk_of_a_session_turn(tmp_path):
    """A multi-sentence turn keeps all of its synthesized text and audio.

    The session synthesizes a reply one sentence chunk at a time, so the
    turn has several TTS ``stage_start`` records.
    """
    session, journal, _artifact_store = _build_session(_MultiSentenceAgent())
    await session._turn_runner.run_streaming_agent("hello", token=None)

    starts = [
        r for r in journal.read() if r.name == "stage_start" and r.data.get("stage") == "tts"
    ]
    assert len(starts) > 1, "expected the reply to be synthesized in several chunks"

    bundle_path = tmp_path / "multi_chunk.zip"
    export_debug_bundle(session, str(bundle_path))
    bundle = RunBundle.load(bundle_path)
    spoken = [f.data["input"] for f in bundle.replay(stages=["tts"]) if f.name == "stage_start"]
    assert "".join(spoken) == _MultiSentenceAgent.REPLY
    audio = b"".join(chunk.data for chunk in bundle.replay_audio())
    assert audio == (_ScriptedTTS.CHUNK_A + _ScriptedTTS.CHUNK_B) * len(starts)
