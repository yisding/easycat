"""What is wrong with a bundle that somebody else made."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from easycat.bundles import _loader as loader
from easycat.bundles._loader import _ArtifactAccumulator, _read_zip_member
from easycat.bundles._models import _ARTIFACT_SIZE_CAP, FORMAT_VERSION
from easycat.bundles.bundle import BundleValidationError, BundleVersionError, RunBundle

from ._helpers import ref_of, write_bundle

_HUGE_NUMBER = b"9" * 5_000


def _manifest(**fields: Any) -> dict[str, Any]:
    return {"manifest": {"format_version": FORMAT_VERSION, **fields}}


@pytest.mark.parametrize(
    ("bundle", "reason"),
    [
        ({"manifest": b"\xff\xfe"}, "INVALID_MANIFEST_JSON"),
        ({"manifest": b'{"format_version": ' + _HUGE_NUMBER + b"}"}, "INVALID_MANIFEST_JSON"),
        ({"manifest": []}, "INVALID_MANIFEST"),
        ({"manifest": {"format_version": "1"}}, "INVALID_MANIFEST"),
        ({"manifest": {"format_version": True}}, "INVALID_MANIFEST"),
        (_manifest(provider_versions=[]), "INVALID_MANIFEST"),
        (_manifest(config_snapshot=[]), "INVALID_MANIFEST"),
        (_manifest(env_metadata=[]), "INVALID_MANIFEST"),
        (_manifest(env_metadata={"python": 314}), "INVALID_MANIFEST"),
        (_manifest(sharing_banner={}), "INVALID_MANIFEST"),
        (_manifest(journal_dropped_records=-1), "INVALID_MANIFEST"),
        (_manifest(journal_dropped_records=True), "INVALID_MANIFEST"),
        (_manifest(journal_dropped_records="1"), "INVALID_MANIFEST"),
        ({"members": {"../etc/passwd": b"pwned"}}, "PATH_TRAVERSAL"),
        ({"members": {"/etc/passwd": b"pwned"}}, "PATH_TRAVERSAL"),
        ({"members": {"artifacts/not-a-sha256.bin": b"data"}}, "INVALID_REF"),
        ({"members": {f"artifacts/{'a' * 64}.bin": b"tampered"}}, "CHECKSUM_MISMATCH"),
        ({"journal": b'{"sequence": 1, "input_ref": "' + b"a" * 64 + b'"}'}, "MISSING_ARTIFACT"),
        ({"journal": b'{"sequence": 1, "output_ref": 7}'}, "INVALID_REF"),
        ({"journal": b'{"sequence": 1, "output_ref": "../secret"}'}, "INVALID_REF"),
        (
            {"journal": json.dumps({"sequence": 1, "metadata": {"x": "y" * 1_100_000}}).encode()},
            "METADATA_TOO_LARGE",
        ),
    ],
)
def test_a_damaged_bundle_is_refused(tmp_path: Path, bundle: dict[str, Any], reason: str) -> None:
    path = write_bundle(tmp_path, **bundle)

    with pytest.raises(BundleValidationError) as raised:
        RunBundle.load(path)

    assert raised.value.reason_code == reason
    assert raised.value.code == "EASYCAT_E402"
    assert raised.value.context["path"] == str(path)


@pytest.mark.parametrize(
    ("journal", "message"),
    [
        (b"\xff\xfe", "not valid UTF-8 at byte 0"),
        (b'{"sequence": 1}\nnot-json\n', "line 2 is not valid JSON"),
        (b'{"sequence": 1}\n[]\n', "line 2 must be a JSON object"),
        (b'{"sequence": ' + _HUGE_NUMBER + b"}\n", "line 1 is not valid JSON"),
        (b'{"name": "missing"}\n', "sequence must be a non-negative integer"),
        (b'{"sequence": true}\n', "sequence must be a non-negative integer"),
        (b'{"sequence": "1"}\n', "sequence must be a non-negative integer"),
        (b'{"sequence": -1}\n', "sequence must be a non-negative integer"),
        (b'{"sequence": 2}\n{"sequence": 2}\n', "strictly greater than previous sequence 2"),
        (b'{"sequence": 2}\n{"sequence": 1}\n', "strictly greater than previous sequence 2"),
    ],
)
def test_a_damaged_line_of_the_journal_is_named(
    tmp_path: Path, journal: bytes, message: str
) -> None:
    with pytest.raises(BundleValidationError, match=message) as raised:
        RunBundle.load(write_bundle(tmp_path, journal=journal))
    assert raised.value.reason_code == "INVALID_JOURNAL"
    with pytest.raises(BundleValidationError, match=message):
        list(RunBundle(journal_ndjson=journal).records())


@pytest.mark.parametrize("sequences", [[0, 1], [-1, 0], [0, -1, 1]])
def test_the_note_that_a_journal_stopped_has_no_place_in_the_order(
    tmp_path: Path, sequences: list[int]
) -> None:
    note = {"sequence": -1, "kind": "degraded", "name": "journal_degraded"}
    records = [note if number == -1 else {"sequence": number} for number in sequences]

    bundle = RunBundle.load(write_bundle(tmp_path, *records))

    assert [record["sequence"] for record in bundle.records()] == sequences


@pytest.mark.parametrize(
    ("manifest", "message"),
    [
        ({"format_version": FORMAT_VERSION + 1}, "newer than"),
        ({"format_version": 0}, "format_version 0 is older than"),
        ({}, "format_version 0 is older than"),
    ],
)
def test_another_format_version_is_refused(
    tmp_path: Path, manifest: dict[str, int], message: str
) -> None:
    with pytest.raises(BundleVersionError, match=message):
        RunBundle.load(write_bundle(tmp_path, manifest=manifest))


@pytest.mark.parametrize(
    ("offset", "value", "message"),
    [(8, 1, "encrypted"), (6, 200, "zip file version 20.0"), (10, 99, "[Cc]ompression method")],
)
def test_an_archive_that_python_cannot_read_is_refused(
    tmp_path: Path, offset: int, value: int, message: str
) -> None:
    path = write_bundle(tmp_path, {"sequence": 1})
    data = bytearray(path.read_bytes())
    data[data.index(b"PK\x01\x02") + offset] = value  # in the entry of the first member
    path.write_bytes(data)

    with pytest.raises(BundleValidationError, match=message) as raised:
        RunBundle.load(path)

    assert raised.value.reason_code == "BAD_ZIP"


def test_two_members_with_one_name_are_refused(tmp_path: Path) -> None:
    with pytest.warns(UserWarning, match="Duplicate name"):
        path = write_bundle(tmp_path, members={"manifest.json": b"{}"})

    with pytest.raises(BundleValidationError, match="duplicate member") as raised:
        RunBundle.load(path)

    assert raised.value.reason_code == "DUPLICATE_MEMBER"


def test_something_else_than_a_bundle_is_refused(tmp_path: Path) -> None:
    (tmp_path / "text.zip").write_text("no archive")
    (tmp_path / "folder.zip").mkdir()

    for name in ("text.zip", "folder.zip"):
        with pytest.raises(BundleValidationError) as raised:
            RunBundle.load(tmp_path / name)
        assert raised.value.reason_code == "BAD_ZIP"
    with pytest.raises(FileNotFoundError) as missing:
        RunBundle.load(tmp_path / "missing.zip")
    assert missing.value.code == "EASYCAT_E402"


# ── Sizes ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("cap", ["_MANIFEST_SIZE_CAP", "_ARTIFACT_SIZE_CAP"])
def test_each_member_has_a_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cap: str
) -> None:
    path = write_bundle(tmp_path, {"sequence": 1})
    monkeypatch.setattr(loader, cap, 5)

    with pytest.raises(BundleValidationError) as raised:
        RunBundle.load(path)

    assert raised.value.reason_code == "SIZE_EXCEEDED"


def test_all_artifacts_together_have_a_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_bundle(tmp_path, artifacts=(b"x" * 60, b"y" * 60))
    assert len(RunBundle.load(path).artifact_blobs) == 2
    monkeypatch.setattr(loader, "_ARTIFACT_SIZE_CAP", 100)

    with pytest.raises(BundleValidationError) as raised:
        RunBundle.load(path)

    assert raised.value.reason_code == "SIZE_EXCEEDED"


def test_an_artifact_over_the_limit_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A few kilobytes of zip can unpack to more memory than the computer has."""
    path = write_bundle(tmp_path, artifacts=(b"x" * 200,))
    read: list[str] = []
    real_read = zipfile.ZipFile.read

    def recording_read(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bytes:
        read.append(member.filename)
        return real_read(archive, member)

    monkeypatch.setattr(zipfile.ZipFile, "read", recording_read)
    monkeypatch.setattr(loader, "_ARTIFACT_SIZE_CAP", 100)

    with pytest.raises(BundleValidationError):
        RunBundle.load(path)

    assert read == ["manifest.json", "journal.ndjson"]


def test_a_size_is_checked_before_the_bytes_are_read() -> None:
    info = zipfile.ZipInfo("journal.ndjson")
    info.file_size = _ARTIFACT_SIZE_CAP + 1

    class _Archive:
        def getinfo(self, _name: str) -> zipfile.ZipInfo:
            return info

        def read(self, _member: zipfile.ZipInfo) -> bytes:
            raise AssertionError("must not be read")

    with pytest.raises(BundleValidationError) as raised:
        _read_zip_member(
            _Archive(),  # type: ignore[arg-type]
            "journal.ndjson",
            missing_reason_code="MISSING_JOURNAL",
            size_limit=_ARTIFACT_SIZE_CAP,
        )
    assert raised.value.reason_code == "SIZE_EXCEEDED"

    artifacts = _ArtifactAccumulator()
    with pytest.raises(BundleValidationError):
        artifacts.ensure_capacity(_ARTIFACT_SIZE_CAP + 1)
    artifacts.add(ref_of(b"small"), b"small")
