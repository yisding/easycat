"""Replay, export and the verdicts of a reviewer, over HTTP."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiohttp")

from easycat.bundles.annotations import load_annotations, sidecar_path
from easycat.bundles.bundle import RunBundle
from easycat.debugger import _sources
from easycat.debugger._bundle_routes import replay_options
from easycat.debugger._sources import SessionSource
from tests._sessions import make_text_session

from ._server_helpers import (
    HEADERS,
    answered_turn,
    debugger_client,
    open_recording,
    record_call,
    recording,
)

# ── Replay ───────────────────────────────────────────────────────


async def test_replay_returns_the_records_without_their_audio(tmp_path: Path) -> None:
    async with debugger_client(open_recording(await record_call(tmp_path))) as client:
        response = await client.post("/api/replay", json={}, headers=HEADERS)
        assert response.status == 200
        answer = await response.json()
        assert answer["frame_count"] == answer["total_frames"] == len(answer["frames"]) > 0
        assert answer["frames_truncated"] is False
        spoken = [frame for frame in answer["frames"] if frame["name"] == "tts_frame"]
        # The page loads the audio of a frame from /api/artifact when it needs it.
        assert [frame["output_blob_size"] for frame in spoken] == [320, 320]
        assert all(frame["output_ref"] for frame in spoken)


async def test_replay_of_a_window_and_of_one_stage(tmp_path: Path) -> None:
    async with debugger_client(open_recording(await record_call(tmp_path))) as client:

        async def frames(**options: Any) -> list[dict[str, Any]]:
            response = await client.post("/api/replay", json=options, headers=HEADERS)
            assert response.status == 200
            return (await response.json())["frames"]

        spoken = await frames(stage_filter=["tts"])
        assert {frame["stage"] for frame in spoken} == {"tts"}
        first = spoken[0]["sequence"]
        window = await frames(from_sequence=first, to_sequence=first)
        assert [frame["sequence"] for frame in window] == [first]


async def test_replay_does_not_block_the_server(tmp_path: Path, monkeypatch) -> None:
    source = open_recording(await record_call(tmp_path))
    threads = []

    def replay(**_options: Any) -> dict[str, Any]:
        threads.append(threading.current_thread())
        return {}

    monkeypatch.setattr(source, "replay", replay)
    async with debugger_client(source) as client:
        assert (await client.post("/api/replay", json={}, headers=HEADERS)).status == 200
    assert threads != [threading.current_thread()]


async def test_replay_of_a_long_call_says_that_it_is_cut(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(_sources, "_REPLAY_FRAME_LIMIT", 3)
    answer = open_recording(await record_call(tmp_path)).replay()
    assert len(answer["frames"]) == answer["frame_count"] == 3
    assert answer["total_frames"] > 3
    assert answer["frames_truncated"] is True


def test_replay_options_are_those_of_run_bundle_replay() -> None:
    body = {"from_sequence": 3, "to_sequence": None, "stage_filter": ["tts"]}
    assert replay_options(body) == {"from_sequence": 3, "to_sequence": None, "stages": ["tts"]}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b'{"from_sequence": "7"}', "from_sequence must be an integer"),
        (b'{"from_sequence": true}', "from_sequence must be an integer"),
        (b'{"to_sequence": []}', "to_sequence must be an integer"),
        (b'{"stage_filter": "tts"}', "stage_filter must be a list of strings"),
        (b'{"stage_filter": [{}]}', "stage_filter must be a list of strings"),
        (b'{"stage_filter": ["ears"]}', "unknown stage(s) in stage_filter: ['ears']"),
        (b'{"rm_rf": "/"}', "unknown key: 'rm_rf'"),
        (b"{not json", "the body must be a JSON object"),
        (b"null", "the body must be a JSON object"),
        # Python refuses to read a number this long.
        (b'{"from_sequence":' + b"9" * 5000 + b"}", "the body must be a JSON object"),
    ],
)
async def test_a_replay_that_makes_no_sense_is_refused(
    tmp_path: Path, body: bytes, message: str
) -> None:
    async with debugger_client(open_recording(await record_call(tmp_path))) as client:
        response = await client.post("/api/replay", data=body, headers=HEADERS)
        assert response.status == 400
        assert await response.json() == {"error_code": "BAD_REQUEST", "message": message}


async def test_a_running_session_cannot_be_replayed() -> None:
    async with debugger_client(SessionSource(make_text_session())) as client:
        assert (await client.post("/api/replay", json={}, headers=HEADERS)).status == 405


# ── Export ───────────────────────────────────────────────────────


@pytest.mark.parametrize("live", [True, False])
async def test_the_export_is_a_bundle_and_leaves_no_file(
    tmp_path: Path, monkeypatch, live: bool
) -> None:
    kept = tmp_path / "temporary"
    kept.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(kept))
    async with make_text_session() as session:
        await session.send_text("hello")
        session.export_debug_bundle(tmp_path / "call.zip")
        source = SessionSource(session) if live else open_recording(tmp_path / "call.zip")
        turn = next(r["turn_id"] for r in source.records() if r["turn_id"])
        async with debugger_client(source) as client:
            for query, name in (("", "session.zip"), (f"?turn={turn}", f"turn-{turn}.zip")):
                response = await client.post(f"/api/export{query}", headers=HEADERS)
                assert response.status == 200
                assert response.headers["Content-Disposition"] == f"attachment; filename={name}"
                (tmp_path / name).write_bytes(await response.read())
                turns = {r["turn_id"] for r in RunBundle.load(tmp_path / name).records()}
                assert turns == ({turn} if query else {turn, None})
    assert list(kept.iterdir()) == []


async def test_an_export_that_makes_no_sense_is_refused(tmp_path: Path) -> None:
    async with debugger_client(open_recording(await record_call(tmp_path))) as client:
        for turn, status in (("no-such-turn", 404), ("x" * 200, 400), ("..%2Fx", 400)):
            response = await client.post(f"/api/export?turn={turn}", headers=HEADERS)
            assert response.status == status
    async with debugger_client(SessionSource(make_text_session(debug="off"))) as client:
        assert (await client.post("/api/export", headers=HEADERS)).status == 409


async def test_a_failed_export_says_so(tmp_path: Path, monkeypatch) -> None:
    source = open_recording(await record_call(tmp_path))

    def full_disk(*_args: Any) -> None:
        raise OSError("disk is full")

    monkeypatch.setattr(source, "export", full_disk)
    async with debugger_client(source) as client:
        response = await client.post("/api/export", headers=HEADERS)
        assert (response.status, await response.text()) == (500, "export failed")


# ── Verdicts ─────────────────────────────────────────────────────


async def test_a_verdict_is_saved_next_to_the_bundle(tmp_path: Path) -> None:
    path = await record_call(tmp_path)
    before = path.read_bytes()
    source = open_recording(path)
    verdict = {"passed": False, "failure_type": "tts_cutoff", "score": 2, "notes": "cut off"}
    async with debugger_client(source) as client:
        assert await (await client.get("/api/annotations")).json() == {"annotations": {}}
        turn = answered_turn(source)
        response = await client.post(
            "/api/annotate", json={"turn_id": turn, **verdict}, headers=HEADERS
        )
        assert response.status == 200
        answer = await response.json()
        assert answer["turn_id"] == turn
        assert answer["annotation"].items() >= verdict.items()
        saved = await (await client.get("/api/annotations")).json()
        assert saved == {"annotations": {turn: answer["annotation"]}}
    assert load_annotations(path) == saved["annotations"]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("verdict", "message"),
    [
        ({"turn_id": "no-such-turn", "passed": True}, "does not exist"),
        ({"turn_id": "../etc/passwd", "passed": True}, "does not exist"),
        ({"passed": True}, "turn_id"),
        ({"failure_type": "bad mood"}, "failure_type"),
        ({"score": 0}, "score"),
        ({"score": 6}, "score"),
    ],
)
async def test_a_verdict_that_makes_no_sense_is_refused(
    tmp_path: Path, verdict: dict[str, Any], message: str
) -> None:
    path = await record_call(tmp_path)
    source = open_recording(path)
    if "failure_type" in verdict or "score" in verdict:
        verdict = {"turn_id": answered_turn(source), **verdict}
    async with debugger_client(source) as client:
        response = await client.post("/api/annotate", json=verdict, headers=HEADERS)
        assert response.status == 400
        assert message in (await response.json())["message"]
    assert not sidecar_path(path).exists()


async def test_only_a_bundle_file_has_verdicts() -> None:
    async with debugger_client(recording([])) as client:
        assert (await client.get("/api/annotations")).status == 405
        assert (await client.post("/api/annotate", json={}, headers=HEADERS)).status == 405
