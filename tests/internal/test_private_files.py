"""What counts as a link in a path that must not have one."""

from __future__ import annotations

import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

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
