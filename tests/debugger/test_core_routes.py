"""The page and the tables behind it, over HTTP."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiohttp")

from easycat.debugger._sources import SessionSource
from tests._sessions import make_text_session

from ._server_helpers import SPEECH, debugger_client, open_recording, record_call, recording


async def _json(client: Any, path: str) -> Any:
    response = await client.get(path)
    assert response.status == 200, await response.text()
    return await response.json()


async def test_the_page_and_its_scripts_are_served() -> None:
    async with debugger_client(recording([])) as client:
        for path, kind in (
            ("/", "text/html"),
            ("/static/aec.js", "javascript"),
            ("/static/waveform.js", "javascript"),
        ):
            response = await client.get(path)
            assert response.status == 200
            assert kind in response.headers["Content-Type"]


async def test_the_tables_of_a_text_call() -> None:
    async with make_text_session() as session:
        await session.send_text("one")
        await session.send_text("two")
        async with debugger_client(SessionSource(session)) as client:
            assert (await _json(client, "/api/manifest"))["session_id"] == session.session_id
            records = await _json(client, "/api/records")
            assert records["total"] == len(records["records"]) > 0
            assert records["scan_truncated"] is False
            assert len((await _json(client, "/api/turns"))["turns"]) == 2
            transcripts = (await _json(client, "/api/transcript"))["transcripts"]
            assert [t["agent"] for t in transcripts] == ["You said one", "You said two"]
            # The page links each sentence to its record.
            names = {r["sequence"]: r["name"] for r in records["records"]}
            assert all(names[t["agent_seq"]] == "stage_complete" for t in transcripts)


async def test_the_tables_of_a_voice_call(tmp_path: Path) -> None:
    async with debugger_client(open_recording(await record_call(tmp_path))) as client:
        [turn] = (await _json(client, "/api/timeline"))["timeline"]
        assert {"vad", "stt", "agent", "tts"} <= {span["stage"] for span in turn["spans"]}
        assert all(s["offset_ms"] >= 0 and s["duration_ms"] >= 0 for s in turn["spans"])
        assert turn["milestones"]["vad_endpoint_to_tts_first_byte_ms"] is not None

        issues = await _json(client, "/api/issues")
        assert issues["total"] == len(issues["issues"])
        assert set(issues["summary"]) == {"error", "warning", "info"}

        spoken = (await _json(client, "/api/records?name=tts_frame"))["records"]
        for record, pcm in zip(spoken, SPEECH, strict=True):
            response = await client.get(f"/api/artifact/{record['output_ref']}")
            assert response.status == 200
            assert await response.read() == pcm


@pytest.mark.parametrize(
    ("ref", "status"),
    [("0" * 64, 404), ("notahash", 400), ("z" * 64, 400), ("..%2Fetc%2Fpasswd", 400)],
)
async def test_an_artifact_that_is_not_there(ref: str, status: int) -> None:
    async with debugger_client(recording([])) as client:
        assert (await client.get(f"/api/artifact/{ref}")).status == status


_RECORDS: list[dict[str, Any]] = [
    {"sequence": 1, "name": "stage_start", "turn_id": "t1", "data": {"stage": "stt"}},
    {"sequence": 2, "name": "stt_final", "turn_id": "t1", "data": {"text": "Hello"}},
    {"sequence": 3, "name": "stage_start", "turn_id": "t1", "data": {"stage": "tts"}},
    {"sequence": 4, "name": "error", "turn_id": "t2", "error": {"type": "Boom"}},
    {"sequence": 5, "name": "tts_frame", "turn_id": "t2", "data": {"stage": "tts"}},
]


@pytest.mark.parametrize(
    ("query", "sequences", "total"),
    [
        ("", [1, 2, 3, 4, 5], 5),
        ("stage=tts", [3, 5], 2),
        ("turn=t2", [4, 5], 2),
        ("name=stt_final&name=tts_frame", [2, 5], 2),
        ("from=2&to=4", [2, 3, 4], 3),
        ("errors=1", [4], 1),
        ("q=hello", [2], 1),
        ("q=t.s&regex=1&turn=t2", [5], 1),
        # The total is that of all pages.
        ("limit=2&offset=1", [2, 3], 5),
        ("stage=tts&limit=1", [3], 2),
        ("q=tts&limit=1&offset=1", [5], 2),
    ],
)
async def test_records_are_filtered_and_paged(
    query: str, sequences: list[int], total: int
) -> None:
    async with debugger_client(recording(_RECORDS)) as client:
        answer = await _json(client, f"/api/records?{query}")
    assert [record["sequence"] for record in answer["records"]] == sequences
    assert answer["total"] == total


@pytest.mark.parametrize(
    ("query", "message"),
    [
        *((f"{name}=x", "from/to/limit/offset must be integers") for name in ("from", "to")),
        *((f"{name}=x", "from/to/limit/offset must be integers") for name in ("limit", "offset")),
        ("offset=-5", "invalid query parameters"),
        ("limit=0", "invalid query parameters"),
        ("limit=-1&q=tts", "invalid query parameters"),
        *(
            (search, "the search is too long, or its regular expression cannot be used")
            for search in ("regex=1&q=%5B", "regex=1&q=(a%2B)%2B$", f"q={'x' * 2000}")
        ),
    ],
)
async def test_a_query_that_makes_no_sense_is_refused(query: str, message: str) -> None:
    async with debugger_client(recording(_RECORDS)) as client:
        response = await client.get(f"/api/records?{query}")
        assert response.status == 400
        assert await response.text() == message
