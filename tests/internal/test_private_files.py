"""Files that only their owner can read, also where the system lacks a safe call for it."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from easycat._internal import private_files
from easycat._internal.private_files import path_is_link_or_reparse


def _lstat_gives(monkeypatch: pytest.MonkeyPatch, guarded: Path, result: object) -> None:
    real_lstat = type(guarded).lstat

    def lstat(path: Path) -> object:
        if path != guarded:
            return real_lstat(path)
        if isinstance(result, OSError):
            raise result
        return result

    monkeypatch.setattr(type(guarded), "lstat", lstat)


def test_a_junction_on_windows_is_a_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    junction = SimpleNamespace(
        st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
    _lstat_gives(monkeypatch, tmp_path, junction)

    assert path_is_link_or_reparse(tmp_path)


def test_a_path_that_cannot_be_checked_counts_as_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _lstat_gives(monkeypatch, tmp_path, PermissionError("denied"))

    assert path_is_link_or_reparse(tmp_path)


def test_a_file_that_is_swapped_while_it_is_opened_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, theirs = tmp_path / "journal.sqlite", tmp_path / "theirs"
    ours.touch(0o644)
    theirs.touch(0o644)
    real_open = os.open

    def swapping_open(path: Path, flags: int) -> int:
        fd = real_open(path, flags)
        theirs.replace(ours)
        return fd

    monkeypatch.setattr(private_files.os, "open", swapping_open)

    with pytest.raises(OSError, match="Refusing"):
        private_files.chmod_private_file(ours)

    assert stat.S_IMODE(ours.stat().st_mode) == 0o644


def test_a_system_without_fchmod_still_gets_private_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(private_files.os, "fchmod", None)
    monkeypatch.setattr(private_files, "_SUPPORTS_DIRECTORY_HANDLES", False)
    folder = tmp_path / "private"
    secret = folder / "secret"

    private_files.mkdir_private(folder)
    private_files.touch_private_file(secret)

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(secret.stat().st_mode) == 0o600


def test_a_system_without_descriptor_relative_io_still_gets_a_private_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(private_files, "_SUPPORTS_DESCRIPTOR_PRIVATE_COPY", False)
    source, target = tmp_path / "journal.sqlite", tmp_path / "copy.sqlite"
    source.write_bytes(b"durable journal")

    private_files.copy_private_file(source, target)

    assert target.read_bytes() == b"durable journal"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
