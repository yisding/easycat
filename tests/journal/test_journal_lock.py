"""Which lock file belongs to a journal, and what a claim on it does."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from easycat.journal._lock import _LOCK_BUCKET_COUNT, _lock_path, journal_file_claim


@pytest.fixture
def target(tmp_path: Path) -> Path:
    (tmp_path / "journals").mkdir()
    return tmp_path / "journals" / "session.sqlite"


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("this system has no symbolic links")


def test_the_lock_file_is_one_of_a_fixed_number_next_to_the_target(target: Path) -> None:
    names = {f".easycat-journal-{number:03d}.lock" for number in range(_LOCK_BUCKET_COUNT)}

    lock_path = _lock_path(target, "journal")

    assert lock_path.parent == target.parent.resolve()
    assert lock_path.name in names
    assert _lock_path(target, "artifact").name.startswith(".easycat-artifact-")


@pytest.mark.parametrize("name", ["SESSION.SQLITE", "session.sqlite. "])
def test_two_names_for_one_file_on_windows_share_a_lock(target: Path, name: str) -> None:
    with journal_file_claim(target, blocking=True) as claimed:
        assert claimed
        with journal_file_claim(target.with_name(name), blocking=False) as claimed_again:
            assert not claimed_again
    with journal_file_claim(target.with_name(name), blocking=False) as claimed_later:
        assert claimed_later


def test_windows_separators_do_not_matter(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os.path, "normcase", lambda path: path.replace("/", "\\").lower())
    assert _lock_path(target, "journal") == _lock_path(
        target.parent / "." / target.name, "journal"
    )


def test_a_link_to_the_directory_gives_the_same_lock(tmp_path: Path, target: Path) -> None:
    _symlink(tmp_path / "alias", target.parent)

    assert _lock_path(tmp_path / "alias" / target.name, "journal") == _lock_path(target, "journal")


def test_a_target_that_is_a_link_does_not_move_the_lock(tmp_path: Path, target: Path) -> None:
    outside = tmp_path / "outside.sqlite"
    outside.touch()
    _symlink(target, outside)

    assert _lock_path(target, "journal").parent == target.parent.resolve()


def test_an_unusable_lock_file_is_an_error_only_for_who_waits(target: Path) -> None:
    _lock_path(target, "journal").mkdir()

    with journal_file_claim(target, blocking=False) as claimed:
        assert not claimed
    with pytest.raises(OSError), journal_file_claim(target, blocking=True):
        pass
