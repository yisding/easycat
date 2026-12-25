"""The stores for audio and other large payloads."""

from __future__ import annotations

import hashlib
import logging
import os
import struct
from pathlib import Path

import pytest

from easycat.journal import _artifact_files as artifact_files
from easycat.journal import artifacts as artifacts_module
from easycat.journal.artifacts import (
    ArtifactStore,
    FilesystemArtifactStore,
    InMemoryArtifactStore,
    SnapshotArtifactStore,
    remove_session_artifacts,
)

# How a folder is opened: one at a time by its handle, or by its path as on Windows.
FOLDER_ACCESS = ["by handle", "by path"]


def _ref(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _choose_folder_access(access: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if access == "by path":
        monkeypatch.setattr(artifact_files, "_OPENS_BY_FOLDER", False)
    elif not artifact_files._OPENS_BY_FOLDER:
        pytest.skip("this system cannot open a file by the handle of its folder")


@pytest.fixture(params=["memory", *FOLDER_ACCESS])
def new_store(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    if request.param == "memory":
        return InMemoryArtifactStore
    _choose_folder_access(request.param, monkeypatch)
    return lambda **options: FilesystemArtifactStore("sess", data_dir=tmp_path, **options)


@pytest.fixture(params=FOLDER_ACCESS)
def folder_access(request, monkeypatch: pytest.MonkeyPatch) -> None:
    _choose_folder_access(request.param, monkeypatch)


def test_a_payload_is_kept_under_its_hash(new_store) -> None:
    store = new_store()

    ref = store.put(b"hello world")

    assert isinstance(store, ArtifactStore)
    assert ref == _ref(b"hello world")
    assert store.has(ref)
    assert store.get(ref) == b"hello world"
    assert store.put(b"hello world") == ref

    store.delete(ref)
    assert not store.has(ref)
    assert store.get(ref) is None


@pytest.mark.parametrize("ref", ["", "missing", "0" * 64, "../../../secret", "../" + "a" * 61])
def test_an_unknown_ref_has_no_payload(new_store, tmp_path: Path, ref: str) -> None:
    (tmp_path / "secret").write_bytes(b"outside")
    store = new_store()
    kept = store.put(b"kept")

    store.delete(ref)

    assert not store.has(ref)
    assert store.get(ref) is None
    assert store.get_head_tail(ref, byte_cap=4) is None
    assert store.get(kept) == b"kept"
    assert (tmp_path / "secret").read_bytes() == b"outside"


def test_a_full_store_refuses_new_payloads_and_keeps_the_old_ones(new_store, caplog) -> None:
    store = new_store(max_bytes=100)
    first = store.put(b"a" * 60)

    with caplog.at_level(logging.WARNING, logger="easycat.journal.artifacts"):
        assert store.put(b"b" * 60) == ""
        assert store.put(b"c" * 60) == ""

    assert store.get(first) == b"a" * 60
    assert store.put(b"a" * 60) == first
    assert store.put(b"d" * 40)
    assert caplog.text.count("reached max_bytes 100") == 1

    store.delete(first)
    assert store.put(b"b" * 60)


def test_a_write_can_be_undone_until_somebody_stores_the_same_bytes(new_store) -> None:
    store = new_store()

    undone = store.put_with_cleanup_token(b"undone")
    assert undone.created
    assert not store.delete_if_cleanup_token(undone.ref, "another token")
    assert store.delete_if_cleanup_token(undone.ref, undone.cleanup_token)
    assert not store.has(undone.ref)

    shared = store.put_with_cleanup_token(b"shared")
    again = store.put_with_cleanup_token(b"shared")
    assert (again.ref, again.created, again.cleanup_token) == (shared.ref, False, None)
    assert not store.delete_if_cleanup_token(shared.ref, shared.cleanup_token)
    assert store.has(shared.ref)


def test_the_token_of_a_deleted_payload_does_not_delete_the_next_one(new_store) -> None:
    store = new_store()
    first = store.put_with_cleanup_token(b"same bytes")
    store.delete(first.ref)
    store.put_with_cleanup_token(b"same bytes")

    assert not store.delete_if_cleanup_token(first.ref, first.cleanup_token)
    assert store.has(first.ref)


def test_a_store_forgets_old_cleanup_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifacts_module, "_MAX_CLEANUP_TOKENS", 2)
    store = InMemoryArtifactStore()

    receipts = [store.put_with_cleanup_token(bytes([number])) for number in range(3)]

    undone = [store.delete_if_cleanup_token(item.ref, item.cleanup_token) for item in receipts]
    assert undone == [False, True, True]


@pytest.mark.parametrize("extra", [b"", b"\x00"], ids=["even", "odd"])
@pytest.mark.parametrize("snapshot", [False, True])
def test_the_ends_of_a_payload_hold_whole_frames(new_store, extra: bytes, snapshot: bool) -> None:
    payload = struct.pack("<h", 0) * 64 + struct.pack("<h", 32767) * 64 + extra
    store = new_store()
    ref = store.put(payload)
    if snapshot:
        store = SnapshotArtifactStore({ref: payload})

    ends = store.get_head_tail(ref, byte_cap=16, align=2)

    assert ends == struct.pack("<h", 0) * 8 + struct.pack("<h", 32767) * 8
    assert store.get_head_tail(ref, byte_cap=17, align=2) == ends
    assert store.get_head_tail(ref, byte_cap=16) == payload[:16] + payload[-16:]
    assert store.get_head_tail(ref, byte_cap=len(payload)) == payload


def test_a_snapshot_keeps_the_payloads_of_a_closed_store() -> None:
    store = InMemoryArtifactStore()
    ref = store.put(b"data")
    snapshot = SnapshotArtifactStore(store._store)

    store.close()
    snapshot.delete(ref)

    assert not store.has(ref)
    assert snapshot.get(ref) == b"data"
    assert snapshot.put(b"more") == ""


# ── Files ─────────────────────────────────────────────────────────


def test_a_new_store_does_not_touch_the_disk(tmp_path: Path) -> None:
    FilesystemArtifactStore("sess", data_dir=tmp_path)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("session_id", [".", "..", "../escape", r"..\escape", "/absolute", "a/b"])
def test_a_session_id_cannot_leave_the_data_folder(tmp_path: Path, session_id: str) -> None:
    with pytest.raises(ValueError, match="session_id must"):
        FilesystemArtifactStore(session_id, data_dir=tmp_path)


def test_a_second_store_sees_the_files_and_counts_them(tmp_path: Path) -> None:
    ref = FilesystemArtifactStore("sess", data_dir=tmp_path).put(b"a" * 60)

    store = FilesystemArtifactStore("sess", data_dir=tmp_path, max_bytes=100)

    assert store.get(ref) == b"a" * 60
    assert store.put(b"b" * 41) == ""
    assert store.put(b"b" * 40)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")
def test_only_the_owner_can_read_the_files(tmp_path: Path, folder_access: None) -> None:
    session = tmp_path / "artifacts" / "sess"
    session.mkdir(parents=True)
    (tmp_path / "artifacts").chmod(0o755)
    session.chmod(0o755)
    previous_umask = os.umask(0)
    try:
        ref = FilesystemArtifactStore("sess", data_dir=tmp_path).put(b"private")
    finally:
        os.umask(previous_umask)

    blob = session / ref[:2] / f"{ref}.bin"
    folders = [tmp_path / "artifacts", session, blob.parent]
    assert [path.stat().st_mode & 0o777 for path in folders] == [0o700] * 3
    assert blob.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("linked", ["blob", "shard", "session", "artifacts", "data folder"])
def test_a_link_is_never_followed(tmp_path: Path, folder_access: None, linked: str) -> None:
    ref = _ref(b"payload")
    blob = Path("artifacts", "sess", ref[:2], f"{ref}.bin")
    link = {
        "blob": tmp_path / "data" / blob,
        "shard": tmp_path / "data" / blob.parent,
        "session": tmp_path / "data" / "artifacts" / "sess",
        "artifacts": tmp_path / "data" / "artifacts",
        "data folder": tmp_path / "data",
    }[linked]
    outside = tmp_path / "outside"
    victim = outside / (tmp_path / "data" / blob).relative_to(link)
    if linked == "blob":
        victim = outside
    victim.parent.mkdir(parents=True, exist_ok=True)
    victim.write_bytes(b"payload")
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside, target_is_directory=outside.is_dir())
    except OSError:
        pytest.skip("this system has no symbolic links")
    store = FilesystemArtifactStore("sess", data_dir=tmp_path / "data")

    assert not store.has(ref)
    assert store.get(ref) is None
    written = store.put(b"payload")
    store.delete(ref)

    assert victim.read_bytes() == b"payload"
    assert [path for path in outside.rglob("*") if path.is_file()] in ([], [victim])
    # A link in place of the file itself is replaced. A link on the way there is an error.
    assert (written == ref) == (linked == "blob" and artifact_files._OPENS_BY_FOLDER)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_in_place_of_a_file_does_not_block(tmp_path: Path) -> None:
    ref = _ref(b"payload")
    shard = tmp_path / "artifacts" / "sess" / ref[:2]
    shard.mkdir(parents=True)
    os.mkfifo(shard / f"{ref}.bin")

    assert FilesystemArtifactStore("sess", data_dir=tmp_path).get(ref) is None


def test_a_failed_write_leaves_nothing_behind(
    tmp_path: Path, folder_access: None, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    store = FilesystemArtifactStore("sess", data_dir=tmp_path, max_bytes=10)

    def write_a_part(fd: int, payload: bytes) -> None:
        os.write(fd, payload[:3])
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(artifact_files, "write_all_fd", write_a_part)
        assert store.put(b"0123456789") == ""

    assert "Could not store artifact" in caplog.text
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []
    assert store.put(b"0123456789")


def test_removing_a_session_deletes_its_files_only(tmp_path: Path) -> None:
    gone = FilesystemArtifactStore("gone", data_dir=tmp_path)
    kept = FilesystemArtifactStore("kept", data_dir=tmp_path)
    ref = gone.put(b"same bytes")
    kept.put(b"same bytes")

    remove_session_artifacts(tmp_path, "gone")
    remove_session_artifacts(tmp_path, "never there")

    assert not (tmp_path / "artifacts" / "gone").exists()
    assert kept.has(ref)


@pytest.mark.parametrize("linked", ["artifacts", "artifacts/sess"])
def test_removing_a_session_does_not_follow_a_link(tmp_path: Path, linked: str) -> None:
    outside = tmp_path / "outside"
    (outside / "sess").mkdir(parents=True)
    (outside / "sess" / "file").touch()
    link = tmp_path / linked
    link.parent.mkdir(exist_ok=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system has no symbolic links")

    remove_session_artifacts(tmp_path, "sess")

    assert (outside / "sess" / "file").exists()
