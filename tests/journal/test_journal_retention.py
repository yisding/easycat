"""Which journals ``run_retention`` removes, and which it must leave alone.

Every journal that closes runs it with the default limits, so these tests write all their
journals first, and only then make some of them old.
"""

from __future__ import annotations

import os
import sqlite3
import tarfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from easycat.journal import SqliteJournal, run_retention
from easycat.journal import retention as journal_retention_module

from ._helpers import add, file_mode


def _seed_journal(data_dir: Path, session_id: str) -> Path:
    journal = SqliteJournal(session_id, data_dir=data_dir)
    add(journal)
    journal.close()
    return journal.db_path


def _seed_whole_session(data_dir: Path, session_id: str, *, mtime: float) -> dict[str, Path]:
    """A journal with everything that belongs to it: two sidecar files and an artifact."""
    db_path = _seed_journal(data_dir, session_id)
    artifacts = data_dir / "artifacts" / session_id
    paths = {
        "db": db_path,
        "wal": db_path.with_name(db_path.name + "-wal"),
        "shm": db_path.with_name(db_path.name + "-shm"),
        "artifact": artifacts / "audio" / "chunk.raw",
    }
    paths["artifact"].parent.mkdir(parents=True)
    for name in ("wal", "shm", "artifact"):
        paths[name].write_bytes(f"{name} of {session_id}".encode() * 8)
    for path in paths.values():
        os.utime(path, (mtime, mtime))
    return {**paths, "artifact_dir": artifacts}


def _backdate(db_path, *, age_days: float) -> None:
    """Back-date a journal (and its sidecars) by ``age_days``."""
    mtime = time.time() - age_days * 86400
    for suffix in ("", "-wal", "-shm"):
        sidecar = type(db_path)(str(db_path) + suffix)
        if sidecar.exists():
            os.utime(sidecar, (mtime, mtime))


def _mark_live_pid(db_path: Path, pid: int) -> None:
    """Make a closed journal look like that of a session which runs in process *pid*."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO session_state (key, value) VALUES ('live_pid', ?)",
            (str(pid),),
        )
        conn.commit()
    finally:
        conn.close()


def test_age_window_archives_stale_journal_keeps_fresh(tmp_path):
    stale = _seed_journal(tmp_path, "stale-sess")
    fresh = _seed_journal(tmp_path, "fresh-sess")
    _backdate(stale, age_days=30)
    _backdate(fresh, age_days=1)

    # Count/size caps are well under the limits; only the age window applies.
    removed = run_retention(
        tmp_path,
        max_sessions=50,
        max_bytes=2 * 1024 * 1024 * 1024,
        max_age_days=14,
        mode="archive",
    )

    assert removed == 1
    assert not stale.exists()
    assert fresh.exists()
    archives = list((tmp_path / "archive").glob("*.tar.gz"))
    assert [p.name for p in archives] == ["stale-sess.tar.gz"]


def test_failed_source_removal_does_not_accumulate_duplicate_archives(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _seed_journal(tmp_path, "stuck")
    monkeypatch.setattr(
        journal_retention_module,
        "_remove_session",
        lambda _root, _path: False,
    )

    for _ in range(2):
        assert (
            run_retention(
                tmp_path,
                max_sessions=0,
                max_age_days=10**9,
                mode="archive",
            )
            == 0
        )

    assert source.exists()
    assert list((tmp_path / "archive").iterdir()) == []


def test_archive_retention_preserves_prior_archive_for_reused_session_id(tmp_path):
    """A later reuse of an id must not overwrite its earlier archive."""
    _seed_journal(tmp_path, "reused-sess")
    assert (
        run_retention(
            tmp_path,
            max_sessions=0,
            max_age_days=10**9,
            mode="archive",
        )
        == 1
    )

    archive_dir = tmp_path / "archive"
    first_archive = archive_dir / "reused-sess.tar.gz"
    first_bytes = first_archive.read_bytes()

    _seed_journal(tmp_path, "reused-sess")
    assert (
        run_retention(
            tmp_path,
            max_sessions=0,
            max_age_days=10**9,
            mode="archive",
        )
        == 1
    )

    assert first_archive.read_bytes() == first_bytes
    assert (archive_dir / "reused-sess-1.tar.gz").exists()


def test_age_window_delete_mode_removes_stale_without_archive(tmp_path):
    stale = _seed_journal(tmp_path, "stale-sess")
    fresh = _seed_journal(tmp_path, "fresh-sess")
    _backdate(stale, age_days=30)
    _backdate(fresh, age_days=1)

    removed = run_retention(tmp_path, max_age_days=14, mode="delete")

    assert removed == 1
    assert not stale.exists()
    assert fresh.exists()
    assert not (tmp_path / "archive").exists()


def test_age_window_can_be_disabled_with_large_window(tmp_path):
    stale = _seed_journal(tmp_path, "stale-sess")
    _backdate(stale, age_days=30)

    removed = run_retention(tmp_path, max_age_days=10**9, mode="delete")

    assert removed == 0
    assert stale.exists()


def test_a_journal_that_vanishes_during_the_sweep_frees_its_bytes(tmp_path, monkeypatch):
    """The crash sweep of another session can move a file after this one has listed it."""
    stale = _seed_journal(tmp_path, "stale-sess")
    fresh = _seed_journal(tmp_path, "fresh-sess")
    _backdate(stale, age_days=30)
    _backdate(fresh, age_days=1)
    fresh_bytes = journal_retention_module._session_bytes(tmp_path, fresh)
    assert fresh_bytes is not None
    sweep = journal_retention_module._RetentionSweep
    prune_older_than = sweep.prune_older_than

    def vanish_first(self, cutoff):
        stale.unlink()
        prune_older_than(self, cutoff)

    monkeypatch.setattr(sweep, "prune_older_than", vanish_first)

    # Bytes of the vanished file that still counted would cost the fresh journal its place.
    removed = run_retention(tmp_path, max_age_days=14, max_bytes=fresh_bytes + 1, mode="delete")

    assert removed == 0
    assert fresh.exists()


def test_only_the_newest_journals_stay_when_there_are_too_many(tmp_path):
    paths = [_seed_journal(tmp_path, f"sess-{i}") for i in range(5)]
    for i, path in enumerate(paths):
        _backdate(path, age_days=5 - i)

    assert run_retention(tmp_path, max_sessions=3) == 2

    assert [path.exists() for path in paths] == [False, False, True, True, True]


@pytest.mark.parametrize("mode", ["archive", "delete"])
def test_a_session_goes_with_its_sidecar_files_and_artifacts(tmp_path, mode):
    now = time.time()
    old = _seed_whole_session(tmp_path, "old-sess", mtime=now - 2)
    new = _seed_whole_session(tmp_path, "new-sess", mtime=now - 1)
    size = journal_retention_module._session_bytes
    max_bytes = size(tmp_path, old["db"]) + size(tmp_path, new["db"]) - 1

    assert run_retention(tmp_path, max_bytes=max_bytes, mode=mode) == 1

    assert not any(path.exists() for path in old.values())
    assert all(path.exists() for path in new.values())
    archive = tmp_path / "archive" / "old-sess.tar.gz"
    assert archive.exists() is (mode == "archive")
    if mode == "archive":
        with tarfile.open(archive, "r:gz") as tar:
            assert {"old-sess.sqlite", "artifacts/old-sess/audio/chunk.raw"} <= set(tar.getnames())


def test_only_the_owner_can_read_an_archive(tmp_path, permissive_umask):
    _seed_journal(tmp_path, "sess")

    assert run_retention(tmp_path, max_sessions=0, mode="archive") == 1

    archive = tmp_path / "archive" / "sess.tar.gz"
    assert file_mode(archive.parent) == 0o700
    assert file_mode(archive) == 0o600
    with tarfile.open(archive, "r:gz") as tar:
        assert {member.mode & 0o777 for member in tar} <= {0o600, 0o700}


def test_retention_no_journals_dir_age_window(tmp_path):
    removed = run_retention(tmp_path / "nonexistent", max_age_days=14)
    assert removed == 0


def test_retention_ignores_symlinked_journal_file(tmp_path):
    outside_root = tmp_path / "outside"
    target = _seed_journal(outside_root, "target")
    journals = tmp_path / "journals"
    journals.mkdir()
    linked = journals / "linked.sqlite"
    linked.symlink_to(target)

    removed = run_retention(tmp_path, max_sessions=0, max_age_days=10**9, mode="archive")

    assert removed == 0
    assert linked.is_symlink()
    assert target.exists()
    assert not (tmp_path / "archive").exists()


def test_archive_session_symlink_returns_failure_sentinel(tmp_path):
    outside_root = tmp_path / "outside"
    target = _seed_journal(outside_root, "target")
    journals = tmp_path / "journals"
    journals.mkdir()
    linked = journals / "linked.sqlite"
    linked.symlink_to(target)

    assert journal_retention_module._archive_session(tmp_path, linked) is None
    assert linked.is_symlink()
    assert target.exists()
    assert not (tmp_path / "archive").exists()


def test_retention_refuses_symlinked_archive_directory(tmp_path):
    stale = _seed_journal(tmp_path, "stale-sess")
    target = tmp_path / "outside-archive"
    target.mkdir()
    os.chmod(target, 0o755)
    archive = tmp_path / "archive"
    archive.symlink_to(target, target_is_directory=True)

    removed = run_retention(tmp_path, max_sessions=0, max_age_days=10**9, mode="archive")

    assert removed == 0
    assert stale.exists()
    assert archive.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o755
    assert list(target.iterdir()) == []


# --- Journals that are in use ---


def test_age_window_skips_journal_with_live_pid(tmp_path):
    """A journal whose ``live_pid`` is this running process is never swept."""
    live = _seed_journal(tmp_path, "live-sess")
    _backdate(live, age_days=30)  # Old enough to trip the age window.
    _mark_live_pid(live, os.getpid())  # ...but still owned by a live process.

    removed = run_retention(tmp_path, max_age_days=14, mode="archive")

    assert removed == 0
    assert live.exists()
    assert not (tmp_path / "archive").exists()


def test_age_window_does_not_trust_reused_pid_marker(tmp_path):
    """An alive PID with a stale process-start token is not a live owner."""
    from easycat.journal.crash_sweep import _boot_id, _process_start_token

    start_token = _process_start_token(os.getpid())
    boot_id = _boot_id()
    if start_token is None or boot_id is None:
        pytest.skip("process start identity requires readable Linux /proc")
    stale = _seed_journal(tmp_path, "reused-sess")
    conn = sqlite3.connect(str(stale))
    try:
        conn.execute(
            "INSERT OR REPLACE INTO session_state (key, value) VALUES ('live_pid', ?)",
            (str(os.getpid()),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO session_state (key, value) VALUES ('live_pid_start', ?)",
            (f"{boot_id}:{int(start_token) + 1}",),
        )
        conn.commit()
    finally:
        conn.close()
    _backdate(stale, age_days=30)

    removed = run_retention(tmp_path, max_age_days=14, mode="delete")

    assert removed == 1
    assert not stale.exists()


def test_caps_skip_journal_with_live_pid_prune_stale_instead(tmp_path):
    """Under the count cap the live journal is preserved; a stale one goes."""
    live = _seed_journal(tmp_path, "live-sess")
    stale = _seed_journal(tmp_path, "stale-sess")
    # Make the live (oldest) journal the cap-pass's first candidate.
    _backdate(live, age_days=2)
    _backdate(stale, age_days=1)
    _mark_live_pid(live, os.getpid())

    # max_sessions=1 with the age window disabled: the cap must reclaim space,
    # but it must skip the live journal and remove the stale one instead.
    removed = run_retention(tmp_path, max_sessions=1, max_age_days=10**9, mode="delete")

    assert removed == 1
    assert live.exists()
    assert not stale.exists()


def test_retention_skips_journal_holding_write_lock(tmp_path):
    """A journal under an active ``BEGIN IMMEDIATE`` write lock is preserved."""
    held = _seed_journal(tmp_path, "held-sess")
    _backdate(held, age_days=30)

    # Hold a write lock the way an actively-writing session would: clear the
    # clean-close marker (so it does not read as cleanly closed) and hold no
    # live_pid marker, so only the lock probe can detect liveness.
    conn = sqlite3.connect(str(held), isolation_level=None)
    try:
        conn.execute("DELETE FROM session_state WHERE key = 'clean_close'")
        conn.execute("BEGIN IMMEDIATE")
        try:
            removed = run_retention(tmp_path, max_age_days=14, mode="archive")
        finally:
            conn.execute("ROLLBACK")
    finally:
        conn.close()

    assert removed == 0
    assert held.exists()
    assert not (tmp_path / "archive").exists()


def test_retention_rechecks_liveness_after_acquiring_journal_claim(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    """A newly opened journal must not be archived or removed mid-startup."""
    db_path = _seed_journal(tmp_path, "victim")
    _backdate(db_path, age_days=30)
    entered_claim = threading.Event()
    release_claim = threading.Event()
    original_claim = journal_retention_module.journal_file_claim

    @contextmanager
    def delayed_claim(path, *, blocking):
        if path == db_path and not blocking:
            entered_claim.set()
            assert release_claim.wait(2)
        with original_claim(path, blocking=blocking) as claimed:
            yield claimed

    monkeypatch.setattr(journal_retention_module, "journal_file_claim", delayed_claim)
    removed: list[int] = []
    retention_thread = threading.Thread(
        target=lambda: removed.append(run_retention(tmp_path, max_age_days=14, mode="archive")),
    )
    retention_thread.start()
    assert entered_claim.wait(2)

    live = SqliteJournal("victim", data_dir=tmp_path)
    try:
        release_claim.set()
        retention_thread.join(2)
        assert not retention_thread.is_alive()
        assert removed == [0]
        assert db_path.exists()
        add(live, "live")
    finally:
        release_claim.set()
        retention_thread.join(2)
        live.close()


def test_retention_stops_when_another_sweep_holds_oldest_claim(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oldest = _seed_journal(tmp_path, "oldest")
    newest = _seed_journal(tmp_path, "newest")
    _backdate(oldest, age_days=2)
    _backdate(newest, age_days=1)
    original_claim = journal_retention_module.journal_file_claim

    @contextmanager
    def contend_oldest(path, *, blocking):
        if path == oldest and not blocking:
            yield False
            return
        with original_claim(path, blocking=blocking) as claimed:
            yield claimed

    monkeypatch.setattr(journal_retention_module, "journal_file_claim", contend_oldest)

    removed = run_retention(
        tmp_path,
        max_sessions=1,
        max_age_days=10**9,
        mode="delete",
    )

    assert removed == 0
    assert oldest.exists()
    assert newest.exists()


def _two_candidate_sweep(tmp_path):
    """Seed two stale journals and return (sweep, oldest, newest)."""
    oldest = _seed_journal(tmp_path, "oldest")
    newest = _seed_journal(tmp_path, "newest")
    _backdate(oldest, age_days=2)
    _backdate(newest, age_days=1)
    sweep = journal_retention_module._RetentionSweep(tmp_path, [oldest, newest], "delete")
    return sweep, oldest, newest


def test_cap_pass_continues_past_candidate_that_vanished_before_claim(tmp_path) -> None:
    sweep, oldest, newest = _two_candidate_sweep(tmp_path)
    total = sweep._total_bytes
    oldest_bytes = sweep._sizes[oldest]
    newest_bytes = sweep._sizes[newest]
    oldest.unlink()

    sweep.prune_to_caps(max_sessions=0, max_bytes=10**9)

    assert sweep.removed == 1
    assert not newest.exists()
    assert sweep._total_bytes == total - oldest_bytes - newest_bytes
    assert sweep._protected_count == 0


def test_cap_pass_continues_past_candidate_that_vanished_after_claim(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep, oldest, newest = _two_candidate_sweep(tmp_path)
    total = sweep._total_bytes
    oldest_bytes = sweep._sizes[oldest]
    newest_bytes = sweep._sizes[newest]
    original_claim = journal_retention_module.journal_file_claim

    @contextmanager
    def unlink_under_claim(path, *, blocking):
        with original_claim(path, blocking=blocking) as claimed:
            if path == oldest and claimed:
                oldest.unlink()
            yield claimed

    monkeypatch.setattr(journal_retention_module, "journal_file_claim", unlink_under_claim)

    sweep.prune_to_caps(max_sessions=0, max_bytes=10**9)

    assert sweep.removed == 1
    assert not newest.exists()
    assert sweep._total_bytes == total - oldest_bytes - newest_bytes
    assert sweep._protected_count == 0


def test_cap_pass_keeps_bytes_for_candidate_that_became_protected_after_claim(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep, oldest, newest = _two_candidate_sweep(tmp_path)
    total = sweep._total_bytes
    newest_bytes = sweep._sizes[newest]
    original_claim = journal_retention_module.journal_file_claim

    @contextmanager
    def go_live_under_claim(path, *, blocking):
        with original_claim(path, blocking=blocking) as claimed:
            if path == oldest and claimed:
                _mark_live_pid(oldest, os.getpid())
            yield claimed

    monkeypatch.setattr(journal_retention_module, "journal_file_claim", go_live_under_claim)

    sweep.prune_to_caps(max_sessions=0, max_bytes=10**9)

    # The newly live journal is skipped but still occupies space; pruning
    # continues to the next candidate instead of stalling.
    assert sweep.removed == 1
    assert oldest.exists()
    assert not newest.exists()
    assert sweep._protected_count == 1
    assert sweep._total_bytes == total - newest_bytes


def test_age_pass_continues_past_candidate_that_vanished_after_claim(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep, oldest, newest = _two_candidate_sweep(tmp_path)
    original_claim = journal_retention_module.journal_file_claim

    @contextmanager
    def unlink_under_claim(path, *, blocking):
        with original_claim(path, blocking=blocking) as claimed:
            if path == oldest and claimed:
                oldest.unlink()
            yield claimed

    monkeypatch.setattr(journal_retention_module, "journal_file_claim", unlink_under_claim)

    sweep.prune_older_than(time.time())

    assert sweep.removed == 1
    assert not newest.exists()
    assert sweep._total_bytes == 0


@pytest.mark.parametrize(
    ("limits", "other_goes"),
    [
        pytest.param({"max_age_days": 14}, False, id="too old"),
        pytest.param({"max_sessions": 1, "max_age_days": 10**9}, True, id="too many"),
    ],
)
def test_the_journal_of_the_caller_stays_although_it_is_the_oldest(tmp_path, limits, other_goes):
    own = _seed_journal(tmp_path, "own-sess")
    other = _seed_journal(tmp_path, "other-sess")
    _backdate(own, age_days=30)
    _backdate(other, age_days=1)

    removed = run_retention(tmp_path, mode="delete", skip=own, **limits)

    assert removed == int(other_goes)
    assert own.exists()
    assert other.exists() is not other_goes


def test_invalid_mode_raises_instead_of_deleting(tmp_path):
    stale = _seed_journal(tmp_path, "stale-sess")
    _backdate(stale, age_days=30)

    with pytest.raises(ValueError, match="mode must be one of"):
        run_retention(tmp_path, max_age_days=14, mode="Archive")  # type: ignore[arg-type]

    assert stale.exists()
    assert not (tmp_path / "archive").exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_age_days": -1},
        {"max_sessions": -1},
        {"max_bytes": -1},
        {"max_age_days": None},
        {"max_sessions": True},
        {"max_sessions": 1.5},
        {"max_bytes": True},
        {"max_bytes": float("nan")},
        {"max_bytes": float("inf")},
        {"max_age_days": float("nan")},
        {"max_age_days": float("inf")},
        {"max_age_days": "14"},
    ],
)
def test_invalid_limits_raise_before_sweeping(tmp_path, kwargs):
    stale = _seed_journal(tmp_path, "stale-sess")

    with pytest.raises(ValueError, match=next(iter(kwargs))):
        run_retention(tmp_path, mode="delete", **kwargs)

    assert stale.exists()


def test_fractional_age_and_float_byte_limits_are_accepted(tmp_path):
    stale = _seed_journal(tmp_path, "stale-sess")
    _backdate(stale, age_days=1)
    fresh = _seed_journal(tmp_path, "fresh-sess")

    removed = run_retention(tmp_path, max_age_days=0.5, max_bytes=1.5 * 1024**3, mode="delete")

    assert removed == 1
    assert not stale.exists()
    assert fresh.exists()


def test_journal_rejects_invalid_retention_mode_at_construction(tmp_path):
    with pytest.raises(ValueError, match="retention_mode must be one of"):
        SqliteJournal("sess", data_dir=tmp_path, retention_mode="bogus")

    assert not (tmp_path / "journals" / "sess.sqlite").exists()
