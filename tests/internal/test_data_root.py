"""Where EasyCat keeps its journals, their audio and the recordings."""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat._internal.env import data_root
from easycat.bundles.bundle import discover_bundles
from easycat.journal import SqliteJournal


def test_the_folder_you_name_wins_over_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_DATA_DIR", raising=False)
    assert data_root() == Path(".easycat")

    monkeypatch.setenv("EASYCAT_DATA_DIR", "/recordings")
    assert data_root() == Path("/recordings")
    assert data_root("/elsewhere") == Path("/elsewhere")


def test_an_empty_variable_counts_as_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("EASYCAT_DATA_DIR", "")

    SqliteJournal("s1").close()

    assert discover_bundles() == [Path(".easycat/journals/s1.sqlite")]
