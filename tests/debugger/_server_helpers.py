from __future__ import annotations

import asyncio
import contextlib
import pathlib
from collections.abc import AsyncIterator, Mapping
from typing import Any

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.audio.noise_reduction import PassthroughNoiseReducer
from easycat.debugger._sources import DebuggerSource
from easycat.events import (
    BotStoppedSpeaking,
    Event,
    STTEvent,
    STTEventType,
    TTSEvent,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.journal import InMemoryRingBuffer
from easycat.journal.artifacts import InMemoryArtifactStore
from easycat.session._session import Session
from easycat.session._types import SessionParts
from easycat.session.turn_manager import TurnTakingConfig


class _DeterministicAgent:
    async def run(self, text: str, **_kw):  # type: ignore[no-untyped-def]
        return f"reply-{text}"


class _FakeTransport:
    def __init__(self, chunks_in: list[AudioChunk]) -> None:
        self._chunks_in = chunks_in
        self.sent: list[AudioChunk] = []

    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        for chunk in self._chunks_in:
            yield chunk

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.sent.append(chunk)

    async def clear_audio(self) -> None: ...


class _FakeVAD:
    def __init__(self) -> None:
        self._n = 0

    async def process(self, _chunk: AudioChunk) -> AsyncIterator[Event]:
        self._n += 1
        if self._n == 1:
            yield VADStartSpeaking()
        elif self._n == 2:
            yield VADStopSpeaking()

    def configure(self, **_kw): ...


class _FakeSTT:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[STTEvent | None] = asyncio.Queue()

    async def start_stream(self) -> None: ...
    async def send_audio(self, _chunk: AudioChunk) -> None: ...
    async def end_stream(self) -> None:
        await self._queue.put(STTEvent(type=STTEventType.FINAL, text="hi"))
        await self._queue.put(None)

    async def events(self) -> AsyncIterator[STTEvent]:
        while True:
            evt = await self._queue.get()
            if evt is None:
                break
            yield evt


class _FakeAgent:
    async def run(self, text: str) -> str:
        return text.upper()


class _DistinctiveTTS:
    async def synthesize(self, _payload) -> AsyncIterator[TTSEvent]:
        for marker in (b"\x11\x22", b"\x33\x44"):
            chunk = AudioChunk(data=marker * 160, format=PCM16_MONO_16K)
            yield TTSEvent(type=TTSEventType.AUDIO, audio=chunk)

    async def stop(self) -> None: ...
    async def cancel(self) -> None: ...


def _silent_chunk() -> AudioChunk:
    return AudioChunk(data=bytes(320), format=PCM16_MONO_16K)


async def run_one_turn_then_stop(session: Session, *, timeout_s: float = 5.0) -> None:
    """Start *session*, wait until the bot finished its reply, then stop it.

    Waits on ``BotStoppedSpeaking`` instead of a wall-clock sleep: a graceful
    ``stop()`` that lands while the turn's STT commit is still in flight (a
    loaded CI worker can stall a fixed sleep) races the provider end-stream
    and raises instead of producing the bundle the test inspects.
    """
    reply_finished = asyncio.Event()
    subscription = session.on(BotStoppedSpeaking, lambda _event: reply_finished.set())
    try:
        await session.start()
        await asyncio.wait_for(reply_finished.wait(), timeout_s)
    except BaseException:
        # Close the started session, but keep the original failure.
        with contextlib.suppress(Exception):
            await session.stop(force=True)
        raise
    else:
        await session.stop()
    finally:
        subscription.unsubscribe()


async def _build_voice_bundle(tmp_path: pathlib.Path) -> pathlib.Path:
    """Drive a real Session through a turn and write its bundle."""
    artifact_store = InMemoryArtifactStore()
    journal = InMemoryRingBuffer(capacity=1024, artifact_store=artifact_store)
    transport = _FakeTransport(chunks_in=[_silent_chunk(), _silent_chunk()])
    session = Session(
        SessionParts(
            transport=transport,
            vad=_FakeVAD(),
            stt=_FakeSTT(),
            agent=_FakeAgent(),
            tts=_DistinctiveTTS(),
            noise_reducer=PassthroughNoiseReducer(),
            enable_noise_reduction=False,
            turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
            journal=journal,
            artifact_store=artifact_store,
            session_id="debug-ui-test",
        )
    )
    await run_one_turn_then_stop(session)

    bundle_path = tmp_path / "ui.zip"
    session.export_debug_bundle(str(bundle_path))
    return bundle_path


def recording(records: list[dict[str, Any]], artifacts: Mapping[str, bytes]) -> DebuggerSource:
    """Return a source with exactly these records and artifacts."""
    return DebuggerSource(
        label="recording",
        _records_fn=lambda: records,
        _artifact_fn=artifacts.get,
        _manifest_fn=dict,
    )


def audio_record(sequence: int, name: str, ref: str, **data: Any) -> dict[str, Any]:
    """Return a record of turn ``t1`` with audio, which is 16 kHz mono PCM16 unless *data* differs.

    A stage records what it got when it starts, and what it returned when it completes.
    """
    return {
        "sequence": sequence,
        "name": name,
        "turn_id": "t1",
        "input_ref" if name == "stage_start" else "output_ref": ref,
        "data": {"sample_rate": 16_000, "channels": 1, "sample_width": 2, **data},
    }


def answered_turn(source: DebuggerSource) -> str:
    """Return the id of the first turn in which the bot spoke."""
    return next(r["turn_id"] for r in source.records() if r["name"] == "tts_frame")


@contextlib.asynccontextmanager
async def debugger_client(source: DebuggerSource) -> AsyncIterator[Any]:
    """Serve *source* and yield an HTTP client for it."""
    from aiohttp.test_utils import TestClient, TestServer

    from easycat.debugger.server import _make_app

    async with TestClient(TestServer(_make_app(source))) as client:
        yield client


_SAFE_HEADERS = {
    "Host": "localhost:8765",
    "Origin": "http://localhost:8765",
    "Content-Type": "application/json",
}


def crash_dump_bundle(tmp_path, rows, blobs):
    """Write ``rows`` into a SQLite journal, as a crash leaves it, and load that."""
    import hashlib
    import json
    import sqlite3

    from easycat.bundles.bundle import RunBundle
    from easycat.journal.codec import _SQLITE_SCHEMA

    artifacts = tmp_path / "artifacts"
    refs = {}
    for key, blob in blobs.items():
        digest = hashlib.sha256(blob).hexdigest()
        (artifacts / digest[:2]).mkdir(parents=True, exist_ok=True)
        (artifacts / digest[:2] / f"{digest}.bin").write_bytes(blob)
        refs[key] = digest
    db = tmp_path / "journal.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(_SQLITE_SCHEMA)
    for seq, name, mono_ns, data, output_key in rows:
        conn.execute(
            "INSERT INTO journal (sequence, session_id, kind, name, wall_ns, mono_ns, turn_id, "
            "data, output_ref) VALUES (?,'s','event',?,?,?,'t1',?,?)",
            (seq, name, mono_ns, mono_ns, json.dumps(data), refs.get(output_key)),
        )
    conn.commit()
    conn.close()
    return RunBundle.from_partial_journal(db, artifacts)
