"""Recordings to show in the debugger, and a client for its server."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import pathlib
import sqlite3
from collections.abc import AsyncIterator, Mapping
from typing import Any

from easycat import DebugConfig, Session
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.bundles.bundle import RunBundle
from easycat.debugger._sources import DebuggerSource, RecordingSource
from easycat.events import BotStoppedSpeaking
from easycat.journal.codec import _SQLITE_SCHEMA
from easycat.testing.scripted import ScriptedTTS, scripted_session

# What the browser sends with a request of the page itself.
HEADERS = {
    "Host": "localhost:8765",
    "Origin": "http://localhost:8765",
    "Content-Type": "application/json",
}

# What the bot says in :func:`record_call`: two chunks that differ.
SPEECH = [b"\x11\x22" * 160, b"\x33\x44" * 160]


async def finish_call(session: Session) -> Session:
    """Run a session that has one scripted turn until the bot has answered."""
    answered = asyncio.Event()
    session.on(BotStoppedSpeaking, lambda _event: answered.set())
    async with session:
        await asyncio.wait_for(answered.wait(), 5)
        await session.stop()
    return session


async def record_call(
    folder: pathlib.Path, *, capture_aec_reference: bool = False, **settings: Any
) -> pathlib.Path:
    """Write the bundle of a call with one turn. *settings* are those of ``VoiceApp``."""
    debug = DebugConfig(
        level="full", data_dir=folder / "data", capture_aec_reference=capture_aec_reference
    )
    voice = ScriptedTTS([AudioChunk(data=pcm, format=PCM16_MONO_16K) for pcm in SPEECH])
    session = await finish_call(scripted_session(tts=voice, debug=debug, **settings))
    path = folder / "call.zip"
    session.export_debug_bundle(path)
    return path


def open_recording(path: pathlib.Path) -> RecordingSource:
    """Return the source that ``serve_bundle(path)`` shows."""
    return RecordingSource(RunBundle.load(path), label=path.name, annotate_path=path)


class _Records(DebuggerSource):
    def __init__(self, records: list[dict[str, Any]], artifacts: Mapping[str, bytes]) -> None:
        self._records = records
        self._artifacts = artifacts

    def records(self) -> list[dict[str, Any]]:
        return self._records

    def artifact(self, ref: str) -> bytes | None:
        return self._artifacts.get(ref)


def recording(
    records: list[dict[str, Any]], artifacts: Mapping[str, bytes] | None = None
) -> DebuggerSource:
    """Return a source with exactly these records and artifacts."""
    return _Records(records, artifacts or {})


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


def crash_dump_bundle(tmp_path, rows, blobs):
    """Write ``rows`` into a SQLite journal, as a crash leaves it, and load that."""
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
