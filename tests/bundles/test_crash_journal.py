"""Read the SQLite journal that a running or crashed session leaves as a bundle."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.bundles import bundle as bundle_module
from easycat.bundles.bundle import (
    BundleInUseError,
    BundleRecoveryError,
    BundleValidationError,
    BundleVersionError,
    RunBundle,
)
from easycat.bundles.serialize import record_to_dict
from easycat.journal import SqliteJournal
from easycat.journal.artifacts import FilesystemArtifactStore
from easycat.journal.codec import _SQLITE_SCHEMA, JOURNAL_SCHEMA_VERSION
from easycat.journal.records import ErrorInfo, JournalRecordKind

from ._helpers import ref_of


def _write_journal(path: Path, *records: dict[str, Any]) -> Path:
    """Write *records* into a SQLite journal without a session."""
    conn = sqlite3.connect(path)
    conn.executescript(_SQLITE_SCHEMA)
    for record in records:
        conn.execute(
            "INSERT INTO journal (sequence, session_id, kind, data, output_ref) "
            "VALUES (?, 'sess', 'event', ?, ?)",
            (record["sequence"], json.dumps(record.get("data", {})), record.get("output_ref")),
        )
    conn.commit()
    conn.close()
    return path


def _change(path: Path, sql: str, *values: object) -> None:
    conn = sqlite3.connect(path)
    conn.execute(sql, values)
    conn.commit()
    conn.close()


@pytest.fixture
def failed(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """The journal of a session with one failure, and that record as an export has it."""
    journal = SqliteJournal("failed", data_dir=tmp_path)
    error = ErrorInfo(
        type="ExceptionGroup",
        message="outer failure",
        traceback="outer traceback",
        notes="stage=agent",
        children=(ErrorInfo(type="ValueError", message="bad result", notes="tool=lookup"),),
    )
    journal.append(
        JournalRecordKind.EVENT, "agent_failed", "failed", turn_id="t1", data={"a": 1}, error=error
    )
    [record] = journal.read()
    journal.close()
    return tmp_path / "journals" / "failed.sqlite", record_to_dict(record)


def test_a_record_reads_as_in_an_exported_bundle(failed: tuple[Path, dict[str, Any]]) -> None:
    path, exported = failed

    [record] = RunBundle.from_partial_journal(path).records()

    exported = {key: value for key, value in exported.items() if value is not None}
    assert record == exported


@pytest.mark.parametrize("folder", ["runs?blue", "runs#blue"])
def test_a_path_may_have_any_character(tmp_path: Path, folder: str) -> None:
    (tmp_path / folder).mkdir()
    path = _write_journal(tmp_path / folder / "j.sqlite", {"sequence": 1}, {"sequence": 2})

    bundle = RunBundle.from_partial_journal(path)

    assert [record["sequence"] for record in bundle.records()] == [1, 2]


def test_the_note_that_a_journal_stopped_working_is_kept(tmp_path: Path) -> None:
    journal = SqliteJournal("degraded", data_dir=tmp_path)
    circular: dict[str, object] = {}
    circular["self"] = circular
    assert journal.append(JournalRecordKind.EVENT, "boom", "degraded", data=circular) == -1
    journal.close()

    bundle = RunBundle.from_partial_journal(tmp_path / "journals" / "degraded.sqlite")

    [note] = bundle.records()
    assert (note["sequence"], note["kind"], note["name"]) == (-1, "degraded", "journal_degraded")


# ── Damaged and foreign files ─────────────────────────────────────


@pytest.mark.parametrize(
    ("error_children", "message"),
    [
        ("not-json", "error_children is not valid JSON"),
        ('{"type": "ValueError"}', "error_children must be a JSON list"),
        ("null", "error_children must be a JSON list"),
    ],
)
def test_a_damaged_error_is_an_error(failed, error_children: str, message: str) -> None:
    path, _ = failed
    _change(path, "UPDATE journal SET error_children = ?", error_children)

    with pytest.raises(BundleValidationError, match=f"sequence 1 {message}") as raised:
        RunBundle.from_partial_journal(path)

    assert raised.value.reason_code == "INVALID_JOURNAL"


@pytest.mark.parametrize(
    ("data", "kept"),
    [(b"\xff", "b'\\xff'"), ("1" * 5_000, "1" * 5_000), ("{half", "{half")],
)
def test_damaged_data_is_kept_as_it_is(failed, data: object, kept: str) -> None:
    path, _ = failed
    _change(path, "UPDATE journal SET data = ?", data)

    [record] = RunBundle.from_partial_journal(path).records()

    assert record["data"] == kept


@pytest.mark.parametrize(
    ("version", "found"),
    [
        (1, "journal format version 1"),
        (99, "journal format version 99"),
        (None, "no journal format version"),
    ],
)
def test_a_journal_of_another_format_version_is_refused(
    tmp_path: Path, version: int | None, found: str
) -> None:
    path = _write_journal(tmp_path / "other-version.sqlite", {"sequence": 1})
    _change(path, "DELETE FROM schema_version")
    if version is not None:
        _change(path, "INSERT INTO schema_version (version) VALUES (?)", version)

    with pytest.raises(BundleVersionError) as raised:
        RunBundle.from_partial_journal(path)

    assert str(raised.value) == (
        f"{path} has {found}, and this easycat reads only "
        f"version {JOURNAL_SCHEMA_VERSION}. Open it with the easycat that wrote it."
    )


def test_a_file_without_a_journal_is_refused(tmp_path: Path) -> None:
    _change(tmp_path / "other.sqlite", "CREATE TABLE records (sequence INTEGER)")

    with pytest.raises(BundleRecoveryError, match="no recognized journal table found"):
        RunBundle.from_partial_journal(tmp_path / "other.sqlite")
    with pytest.raises(FileNotFoundError):
        RunBundle.from_partial_journal(tmp_path / "missing.sqlite")


def test_a_locked_journal_says_how_to_get_a_readable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "locked.sqlite"
    path.touch()

    def connect(*_args: object, **_options: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    locked = SimpleNamespace(**{**vars(sqlite3), "connect": connect})
    monkeypatch.setattr(bundle_module, "sqlite3", locked)

    with pytest.raises(BundleInUseError) as raised:
        RunBundle.from_partial_journal(path)

    assert "Stop the session before inspecting it" in str(raised.value)
    assert "session.export_debug_bundle(...)" in str(raised.value)


# ── Artifacts ─────────────────────────────────────────────────────


def test_artifacts_come_from_the_folder_of_the_session(tmp_path: Path) -> None:
    ref = FilesystemArtifactStore("sess", data_dir=tmp_path).put(b"audio")
    path = _write_journal(tmp_path / "j.sqlite", {"sequence": 1, "output_ref": ref})

    bundle = RunBundle.from_partial_journal(path, tmp_path / "artifacts" / "sess")

    assert bundle.artifact_blobs == {ref: b"audio"}
    assert bundle.artifact_index[ref].size_bytes == 5


def test_a_missing_artifact_is_an_error_only_when_the_folder_is_known(tmp_path: Path) -> None:
    path = _write_journal(tmp_path / "j.sqlite", {"sequence": 1, "output_ref": "a" * 64})

    [record] = RunBundle.from_partial_journal(path).records()
    assert record["output_ref"] == "a" * 64
    with pytest.raises(BundleValidationError) as raised:
        RunBundle.from_partial_journal(path, tmp_path)

    assert raised.value.reason_code == "MISSING_ARTIFACT"


def test_only_files_that_the_store_wrote_are_read(tmp_path: Path) -> None:
    path = _write_journal(tmp_path / "j.sqlite")
    folder = tmp_path / "artifacts"
    linked, misplaced = ref_of(b"outside"), ref_of(b"misplaced")
    for shard in (linked[:2], "other"):
        (folder / shard).mkdir(parents=True)
    (tmp_path / "outside").write_bytes(b"outside")
    (folder / "other" / f"{misplaced}.bin").write_bytes(b"misplaced")
    try:
        (folder / linked[:2] / f"{linked}.bin").symlink_to(tmp_path / "outside")
    except OSError:
        pytest.skip("this system has no symbolic links")

    assert RunBundle.from_partial_journal(path, folder).artifact_blobs == {}


def test_a_changed_artifact_is_an_error(tmp_path: Path) -> None:
    ref = FilesystemArtifactStore("sess", data_dir=tmp_path).put(b"expected")
    folder = tmp_path / "artifacts" / "sess"
    (folder / ref[:2] / f"{ref}.bin").write_bytes(b"tampered")

    with pytest.raises(BundleValidationError) as raised:
        RunBundle.from_partial_journal(_write_journal(tmp_path / "j.sqlite"), folder)

    assert raised.value.reason_code == "CHECKSUM_MISMATCH"
