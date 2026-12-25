"""Read, save and cut a bundle, and find the bundles in a data folder."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from easycat.bundles.bundle import (
    FORMAT_VERSION,
    BundleValidationError,
    RunBundle,
    checkpoint_id,
    discover_bundles,
)
from easycat.bundles.export import export_turn_bundle, slice_bundle_by_turn
from easycat.testing.turns import load_bundle

from ._helpers import ref_of, write_bundle

AUDIO = b"audio"
REPLY = b"reply"


@pytest.fixture
def bundle(tmp_path: Path) -> RunBundle:
    """Two turns. The first has an artifact of its own, and so has the second."""
    return RunBundle.load(
        write_bundle(
            tmp_path,
            {"sequence": 1, "turn_id": "t1", "data": {"stage": "stt"}, "input_ref": ref_of(AUDIO)},
            {
                "sequence": 2,
                "turn_id": "t2",
                "data": {"stage": "tts"},
                "output_ref": ref_of(REPLY),
            },
            {"sequence": 3, "turn_id": "t1", "data": {"stage": "agent"}},
            manifest={
                "format_version": FORMAT_VERSION,
                "provider_versions": {"stt": "openai-1.0"},
            },
            artifacts=(AUDIO, REPLY),
        )
    )


def _sequences(records) -> list[int]:
    return [record["sequence"] for record in records]


def test_a_loaded_bundle_finds_its_records_and_artifacts(bundle: RunBundle) -> None:
    assert bundle.format_version == FORMAT_VERSION
    assert _sequences(bundle.records()) == [1, 2, 3]
    assert _sequences(bundle.filter_by_stage("stt")) == [1]
    assert _sequences(bundle.filter_by_turn("t1")) == [1, 3]
    found = bundle.lookup_by_sequence(2)
    assert found is not None and found["data"] == {"stage": "tts"}
    assert bundle.lookup_by_sequence(999) is None
    assert bundle.artifact_blobs[ref_of(AUDIO)] == AUDIO
    assert bundle.artifact_index[ref_of(AUDIO)].size_bytes == len(AUDIO)


def test_the_test_helper_loads_a_bundle(tmp_path: Path) -> None:
    assert _sequences(load_bundle(write_bundle(tmp_path, {"sequence": 1})).records()) == [1]
    with pytest.raises(FileNotFoundError):
        load_bundle(tmp_path / "missing.zip")


def test_a_checkpoint_id_names_a_record_by_its_sequence() -> None:
    assert checkpoint_id(87) == "cp_87"

    with pytest.raises(ValueError, match="non-negative"):
        checkpoint_id(-1)


# ── Save ──────────────────────────────────────────────────────────


def test_a_saved_bundle_loads_the_same(bundle: RunBundle, tmp_path: Path) -> None:
    out = tmp_path / "saved.zip"

    bundle.save(out)

    saved = RunBundle.load(out)
    assert list(saved.records()) == list(bundle.records())
    assert saved.artifact_blobs == bundle.artifact_blobs
    assert saved.manifest == bundle.manifest


@pytest.mark.parametrize(
    ("journal", "artifacts", "reason"),
    [
        (b"", {"not-a-sha": b"x"}, "INVALID_REF"),
        (b"", {"a" * 64 + "\n": b"x"}, "INVALID_REF"),
        (b"", {ref_of(b"expected"): b"tampered"}, "CHECKSUM_MISMATCH"),
        (b'{"sequence": 1}\nnot-json\n', {}, "INVALID_JOURNAL"),
        (json.dumps({"sequence": 1, "output_ref": "a" * 64}).encode(), {}, "MISSING_ARTIFACT"),
    ],
)
def test_a_damaged_bundle_is_not_saved(
    tmp_path: Path, journal: bytes, artifacts: dict[str, bytes], reason: str
) -> None:
    out = tmp_path / "bad.zip"

    with pytest.raises(BundleValidationError) as raised:
        RunBundle(journal_ndjson=journal, artifact_blobs=artifacts).save(out)

    assert raised.value.reason_code == reason
    assert not out.exists()


def test_save_replaces_an_older_bundle_on_windows_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def rename_on_windows(self, target):
        raise FileExistsError(target)

    monkeypatch.setattr(Path, "rename", rename_on_windows)
    out = tmp_path / "again.zip"
    out.write_bytes(b"old")

    RunBundle().save(out)

    assert RunBundle.load(out).journal_ndjson == b""
    assert list(tmp_path.iterdir()) == [out]


def test_a_failed_save_keeps_the_older_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "again.zip"
    out.write_bytes(b"old")
    write = zipfile.ZipFile.writestr

    def fail_on_the_journal(self, name, data):
        if name == "journal.ndjson":
            raise OSError("disk full")
        write(self, name, data)

    monkeypatch.setattr(zipfile.ZipFile, "writestr", fail_on_the_journal)
    with pytest.raises(OSError, match="disk full"):
        RunBundle().save(out)

    assert out.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [out]


# ── One turn ──────────────────────────────────────────────────────


def test_a_turn_is_cut_out_with_its_artifacts(bundle: RunBundle, tmp_path: Path) -> None:
    out = tmp_path / "t1.zip"

    export_turn_bundle(bundle, "t1", out)

    turn = RunBundle.load(out)
    assert _sequences(turn.records()) == [1, 3]
    assert turn.artifact_blobs == {ref_of(AUDIO): AUDIO}
    assert turn.manifest.provider_versions == {"stt": "openai-1.0"}


def test_an_unknown_turn_cannot_be_cut_out(bundle: RunBundle) -> None:
    with pytest.raises(ValueError, match="No journal records found for turn 'nope'"):
        slice_bundle_by_turn(bundle, "nope")


# ── Discovery ─────────────────────────────────────────────────────


def test_bundles_and_journals_are_found_in_their_folders(tmp_path: Path) -> None:
    assert discover_bundles(str(tmp_path)) == []
    found = [
        tmp_path / "crash-dumps" / "crashed.sqlite",
        tmp_path / "journals" / "live.sqlite",
        tmp_path / "recordings" / "one.zip",
        tmp_path / "recordings" / "two.easycat-bundle",
    ]
    for path in [*found, tmp_path / "recordings" / "notes.txt", tmp_path / "other" / "x.zip"]:
        path.parent.mkdir(exist_ok=True)
        path.touch()

    assert discover_bundles(str(tmp_path)) == found
