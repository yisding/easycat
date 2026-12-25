"""What the page reads from a recording and from a session that is running."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from easycat import DebugConfig
from easycat.bundles.bundle import RunBundle
from easycat.debugger._sources import DebuggerSource, SessionSource
from easycat.journal.records import ErrorInfo, JournalRecordKind
from easycat.testing.scripted import scripted_session
from tests._sessions import make_text_session

from ._server_helpers import finish_call, open_recording, record_call


async def test_a_running_session_shows_each_record_as_soon_as_it_is_written() -> None:
    async with make_text_session() as session:
        source = SessionSource(session)
        before = source.latest_sequence()
        session._journal.append(
            kind=JournalRecordKind.EVENT,
            name="failed",
            session_id=session.session_id,
            error=ErrorInfo(
                type="ExceptionGroup",
                message="pipeline failed",
                children=(ErrorInfo(type="ValueError", message="bad input"),),
            ),
        )

        assert source.latest_sequence() == before + 1
        [failed] = source.records_after(before, 10)
        assert failed == source.records()[-1]
        assert failed["error"]["children"][0]["message"] == "bad input"


async def test_a_running_session_has_the_same_records_as_its_bundle(tmp_path: Path) -> None:
    async with make_text_session() as session:
        await session.send_text("hello")
        session.export_debug_bundle(tmp_path / "call.zip")
        records = list(RunBundle.load(tmp_path / "call.zip").records())
        assert SessionSource(session).records()[: len(records)] == records


async def test_records_after_reads_no_more_than_the_limit(tmp_path: Path) -> None:
    async with make_text_session() as session:
        await session.send_text("hello")
        source = SessionSource(session)
        assert [r["sequence"] for r in source.records_after(3, 2)] == [4, 5]
        assert source.records_after(source.latest_sequence(), 2) == []


async def test_a_session_without_a_journal_is_empty() -> None:
    session = make_text_session(debug="off")
    source = SessionSource(session)
    assert source.records() == source.records_after(0, 10) == []
    assert source.latest_sequence() == 0
    assert source.artifact("0" * 64) is source.artifact_for_analysis("0" * 64) is None
    assert source.manifest()["supports_export"] is False


async def test_the_manifest_says_what_can_be_done(tmp_path: Path) -> None:
    session = make_text_session()
    live = SessionSource(session).manifest()
    saved = open_recording(await record_call(tmp_path)).manifest()
    keys = ("is_live", "supports_replay", "supports_export", "supports_annotate")
    assert [live[key] for key in keys] == [True, False, True, False]
    assert [saved[key] for key in keys] == [False, True, True, True]
    assert DebuggerSource().manifest()["supports_export"] is False


async def test_the_manifest_does_not_tell_where_the_file_is(tmp_path: Path) -> None:
    folder = tmp_path / "a-secret-folder"
    folder.mkdir()
    manifest = open_recording(await record_call(folder)).manifest()
    assert manifest["name"] == "call.zip"
    assert "a-secret-folder" not in json.dumps(manifest)


async def test_both_have_the_audio_of_the_call(tmp_path: Path) -> None:
    debug = DebugConfig(level="full", data_dir=tmp_path / "data")
    session = await finish_call(scripted_session(debug=debug))
    session.export_debug_bundle(tmp_path / "call.zip")
    live, saved = SessionSource(session), open_recording(tmp_path / "call.zip")
    refs = [r["output_ref"] for r in saved.records() if r["name"] == "tts_frame"]
    assert refs
    for ref in refs:
        assert saved.artifact(ref) == live.artifact(ref) == bytes(640)


@pytest.mark.parametrize("live", [True, False])
async def test_the_export_has_everything_or_one_turn(tmp_path: Path, live: bool) -> None:
    async with make_text_session() as session:
        await session.send_text("one")
        await session.send_text("two")
        source: DebuggerSource = SessionSource(session)
        if not live:
            source.export(tmp_path / "call.zip")
            source = open_recording(tmp_path / "call.zip")

        out = tmp_path / "out.zip"
        source.export(out)
        records = list(RunBundle.load(out).records())
        turns = {record["turn_id"] for record in records} - {None}
        assert len(turns) == 2

        wanted = min(turns)
        source.export(out, wanted)
        assert {record["turn_id"] for record in RunBundle.load(out).records()} == {wanted}

        with pytest.raises(ValueError, match="no-such-turn"):
            source.export(tmp_path / "none.zip", "no-such-turn")
