"""Recordings for the tests of the commands that read them."""

from __future__ import annotations

import json
import sqlite3
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from easycat.bundles.bundle import FORMAT_VERSION
from easycat.bundles.serialize import record_to_dict
from easycat.journal.codec import _SQLITE_SCHEMA
from easycat.journal.records import ErrorInfo, JournalRecord, TimingInfo


def event(
    sequence: int,
    name: str,
    *,
    at_ms: float = 0,
    turn_id: str | None = "t1",
    data: dict[str, Any] | None = None,
    error: ErrorInfo | None = None,
    output_ref: str | None = None,
) -> dict[str, Any]:
    """Return a record in the shape that a bundle stores."""
    record = JournalRecord(
        sequence=sequence,
        session_id="sess",
        name=name,
        turn_id=turn_id,
        timing=TimingInfo(wall_ns=1_000_000_000 + int(at_ms * 1_000_000)),
        data=data or {},
        error=error,
        output_ref=output_ref,
    )
    return record_to_dict(record)


def spoken_turn(
    turn_id: str = "t1", *, first: int = 1, start_ms: float = 0, slow_agent_ms: float = 0
) -> list[dict[str, Any]]:
    """Return one answered turn. Its steps take 50, 50, 100 and 100 ms."""
    speech_ended = start_ms
    steps: list[tuple[str, float, dict[str, Any]]] = [
        ("vad_stop_speaking", speech_ended, {}),
        ("stt_final", speech_ended + 50, {"text": "hi"}),
        ("agent_request_started", speech_ended + 100, {}),
        ("agent_delta", speech_ended + 200 + slow_agent_ms, {"text": "hello"}),
        ("tts_frame", speech_ended + 300 + slow_agent_ms, {"audio_bytes": 320}),
    ]
    return [
        event(first + index, name, at_ms=at_ms, turn_id=turn_id, data=data)
        for index, (name, at_ms, data) in enumerate(steps)
    ]


def write_bundle(
    path: Path,
    records: Iterable[Mapping[str, Any]],
    *,
    artifacts: Mapping[str, bytes] | None = None,
    **manifest: Any,
) -> Path:
    """Write a bundle. ``artifacts`` maps the SHA-256 of some bytes to the bytes."""
    return write_raw_bundle(
        path,
        "\n".join(json.dumps(record) for record in records),
        artifacts=artifacts,
        **manifest,
    )


def write_raw_bundle(
    path: Path,
    journal: str | None,
    *,
    artifacts: Mapping[str, bytes] | None = None,
    **manifest: Any,
) -> Path:
    """Write a bundle whose journal is any text, or that has none."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr(
            "manifest.json", json.dumps({"format_version": FORMAT_VERSION, **manifest})
        )
        if journal is not None:
            bundle.writestr("journal.ndjson", journal)
        for ref, data in (artifacts or {}).items():
            bundle.writestr(f"artifacts/{ref}.bin", data)
    return path


def write_journal(path: Path, records: Iterable[Mapping[str, Any]] = ()) -> Path:
    """Write a ``.sqlite`` journal as a crashed session leaves it: rows, and no clean end."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(_SQLITE_SCHEMA)
    for record in records:
        error = record.get("error") or {}
        connection.execute(
            "INSERT INTO journal (sequence, session_id, kind, name, wall_ns, turn_id, "
            "output_ref, data, error_type, error_msg) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record["sequence"],
                record["session_id"],
                record["kind"],
                record["name"],
                record["timing"]["wall_ns"],
                record["turn_id"],
                record["output_ref"],
                json.dumps(record["data"]),
                error.get("type"),
                error.get("message"),
            ),
        )
    connection.commit()
    connection.close()
    return path
