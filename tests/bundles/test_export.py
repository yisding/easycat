"""Write a session to a bundle."""

from __future__ import annotations

import enum
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.bundles import export as export_module
from easycat.bundles.bundle import (
    BundleExists,
    BundleValidationError,
    DebugCaptureDisabledError,
    RunBundle,
)
from easycat.bundles.export import export_debug_bundle
from easycat.journal import InMemoryArtifactStore, InMemoryRingBuffer, SqliteJournal
from easycat.journal.artifacts import FilesystemArtifactStore, SnapshotArtifactStore
from easycat.journal.base import JournalView
from easycat.journal.records import ErrorInfo, JournalRecordKind


class RecordedSession:
    """What the export reads of a session, with a journal and a store that the test fills."""

    def __init__(self, journal: Any = None, artifacts: Any = None) -> None:
        self._debug = "full"
        self._artifact_store = InMemoryArtifactStore() if artifacts is None else artifacts
        self._journal = journal or InMemoryRingBuffer(
            capacity=100, artifact_store=self._artifact_store
        )

    def record(self, name: str = "event", *, payload: bytes | None = None, **fields: Any) -> None:
        if payload is not None:
            fields["output_ref"] = self._artifact_store.put(payload)
        self._journal.append(JournalRecordKind.EVENT, name, "sess", **fields)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "export.zip"


def _names(path: Path) -> list[str]:
    return [record["name"] for record in RunBundle.load(path).records()]


@pytest.mark.parametrize("on_disk", [False, True])
def test_a_bundle_holds_the_records_and_the_artifacts_they_name(
    path: Path, tmp_path: Path, on_disk: bool
) -> None:
    session = RecordedSession()
    if on_disk:
        session = RecordedSession(
            SqliteJournal("sess", data_dir=tmp_path),
            FilesystemArtifactStore("sess", data_dir=tmp_path),
        )
    session.record("spoken", payload=b"audio")
    session._artifact_store.put(b"no record names this")

    export_debug_bundle(session, path)

    bundle = RunBundle.load(path)
    assert [record["name"] for record in bundle.records()] == ["spoken"]
    assert list(bundle.artifact_blobs.values()) == [b"audio"]
    assert bundle.sharing_banner == export_module.DEV_BUNDLE_BANNER
    session._journal.close()


@pytest.mark.parametrize("view", [False, True])
def test_an_object_with_a_journal_is_enough(path: Path, view: bool) -> None:
    journal = InMemoryRingBuffer(capacity=10)
    journal.append(JournalRecordKind.EVENT, "event", "sess")

    export_debug_bundle(SimpleNamespace(journal=JournalView(journal) if view else journal), path)

    assert _names(path) == ["event"]


@pytest.mark.parametrize(
    "session",
    [SimpleNamespace(), SimpleNamespace(_debug="off", _journal=InMemoryRingBuffer(capacity=1))],
)
def test_a_session_that_records_nothing_has_no_bundle(path: Path, session: object) -> None:
    with pytest.raises(DebugCaptureDisabledError, match="debug='off'"):
        export_debug_bundle(session, path)


def test_an_older_bundle_is_replaced_only_on_request(path: Path) -> None:
    session = RecordedSession()
    export_debug_bundle(session, path)
    session.record("later")

    with pytest.raises(BundleExists, match="already exists"):
        export_debug_bundle(session, path)
    assert _names(path) == []
    export_debug_bundle(session, path, overwrite=True)
    assert _names(path) == ["later"]


def test_a_failed_export_keeps_the_older_bundle(
    path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_bytes(b"older bundle")

    def fail(*_args: object, **_options: object) -> None:
        raise RuntimeError("archive write failed")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", fail)
    with pytest.raises(RuntimeError, match="archive write failed") as raised:
        export_debug_bundle(RecordedSession(), path, overwrite=True)

    assert raised.value.code == "EASYCAT_E401"
    assert raised.value.context == {"path": str(path), "detail": "archive write failed"}
    assert path.read_bytes() == b"older bundle"
    assert list(tmp_path.iterdir()) == [path]


def test_a_long_journal_is_read_in_pages(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(export_module, "_JOURNAL_PAGE_SIZE", 10)
    session = RecordedSession()
    reads: list[tuple[int, int | None]] = []
    for _ in range(25):
        session.record()
    frozen = session._journal.snapshot()
    read = frozen.read

    def count_read(start: int = 0, limit: int | None = None) -> list[Any]:
        reads.append((start, limit))
        return read(start=start, limit=limit)

    monkeypatch.setattr(frozen, "read", count_read)
    monkeypatch.setattr(session._journal, "snapshot", lambda: frozen)

    export_debug_bundle(session, path)

    assert len(_names(path)) == 25
    assert reads == [(0, 10), (11, 10), (21, 10)]


def test_what_happens_during_the_export_is_not_in_it(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full buffer drops its oldest record, and the artifact with it."""
    artifacts = InMemoryArtifactStore()
    session = RecordedSession(InMemoryRingBuffer(2, artifact_store=artifacts), artifacts)
    session.record("first", payload=b"first")
    session.record("second", payload=b"second")

    def go_on(_session: object) -> dict[str, Any]:
        session.record("third", payload=b"third")
        session.record("fourth", payload=b"fourth")
        return {}

    monkeypatch.setattr(export_module, "_collect_provider_versions", go_on)
    export_debug_bundle(session, path)

    assert _names(path) == ["first", "second"]
    assert set(RunBundle.load(path).artifact_blobs.values()) == {b"first", b"second"}


def test_a_sqlite_journal_is_read_up_to_where_it_was(
    path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(export_module, "_JOURNAL_PAGE_SIZE", 1)
    session = RecordedSession(SqliteJournal("sess", data_dir=tmp_path))
    session.record("first")
    session.record("second")
    to_dict = export_module.record_to_dict

    def go_on(record: object) -> dict[str, Any]:
        session.record("later")
        return to_dict(record)

    monkeypatch.setattr(export_module, "record_to_dict", go_on)
    export_debug_bundle(session, path)
    session._journal.close()

    assert _names(path) == ["first", "second"]


_REF = "a" * 64


@pytest.mark.parametrize(
    ("ref", "stored", "reason"),
    [
        ("../outside", {"../outside": b"data"}, "INVALID_REF"),
        (_REF, {}, "MISSING_ARTIFACT"),
        (_REF, {_REF: b"other bytes"}, "CHECKSUM_MISMATCH"),
    ],
)
def test_a_bad_artifact_stops_the_export(
    path: Path, ref: str, stored: dict[str, bytes], reason: str
) -> None:
    session = RecordedSession(artifacts=SnapshotArtifactStore(stored))
    session.record(input_ref=ref)

    with pytest.raises(BundleValidationError) as raised:
        export_debug_bundle(session, path)

    assert raised.value.reason_code == reason
    assert not path.exists()


@pytest.mark.parametrize("payload", [None, b"x" * 1_000])
def test_a_bundle_has_a_size_limit(
    path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes | None
) -> None:
    monkeypatch.setattr(export_module, "_ARTIFACT_SIZE_CAP", 900 if payload else 10)
    session = RecordedSession()
    session.record(payload=payload)

    with pytest.raises(BundleValidationError, match="exceed") as raised:
        export_debug_bundle(session, path)

    assert raised.value.reason_code == "SIZE_EXCEEDED"
    assert not path.exists()


def test_artifacts_of_an_earlier_session_with_the_same_id_are_left_out(
    path: Path, tmp_path: Path
) -> None:
    artifacts = FilesystemArtifactStore("sess", data_dir=tmp_path)
    earlier = RecordedSession(SqliteJournal("sess", data_dir=tmp_path), artifacts)
    earlier.record("old", payload=b"private audio")
    earlier._journal.close()
    session = RecordedSession(SqliteJournal("sess", data_dir=tmp_path), artifacts)
    session.record("new", payload=b"new audio")

    export_debug_bundle(session, path)
    session._journal.close()

    assert _names(path) == ["new"]
    assert list(RunBundle.load(path).artifact_blobs.values()) == [b"new audio"]


def test_values_that_json_does_not_know_are_written_as_text(path: Path) -> None:
    class Policy(enum.Enum):
        ALLOW = "allow"

    session = RecordedSession()
    session.record(
        data={"policy": Policy.ALLOW, "nested": {"kind": JournalRecordKind.EVENT}},
        error=ErrorInfo(
            type="ExceptionGroup",
            message="boom",
            children=(ErrorInfo(type="ValueError", message="bad input"),),
        ),
    )

    export_debug_bundle(session, path)

    [record] = RunBundle.load(path).records()
    assert record["kind"] == "event"
    assert set(record["timing"]) == {"wall_ns", "mono_ns", "cpu_ns"}
    assert record["data"] == {"policy": "allow", "nested": {"kind": "event"}}
    assert record["error"]["children"][0]["message"] == "bad input"


# ── Manifest ──────────────────────────────────────────────────────


def test_the_manifest_says_how_many_records_were_dropped(path: Path) -> None:
    session = RecordedSession(InMemoryRingBuffer(capacity=2))
    for _ in range(10):
        session.record()

    export_debug_bundle(session, path)

    assert (
        RunBundle.load(path).manifest.journal_dropped_records == session._journal.dropped_records
    )
    assert session._journal.dropped_records > 0


def test_the_manifest_has_the_settings_without_secrets(path: Path) -> None:
    session = RecordedSession()
    session._config = SimpleNamespace(api_key="sk-secret-123", stt="deepgram")

    export_debug_bundle(session, path)

    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["config_snapshot"] == {"stt": "'deepgram'"}


def test_the_manifest_has_the_version_of_each_provider(path: Path) -> None:
    class AcmeSTT:
        pass

    version = {"provider": "openai_agents", "model": "gpt-test", "sdk_version": "1.2.3"}
    session = RecordedSession()
    session.stt = AcmeSTT()
    session.agent = SimpleNamespace(version_info=lambda: version)

    export_debug_bundle(session, path)

    assert RunBundle.load(path).manifest.provider_versions == {
        "stt": {"provider": "AcmeSTT"},
        "agent": version,
    }
