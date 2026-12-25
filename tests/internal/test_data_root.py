"""Where EasyCat keeps its journals, their audio and the recordings."""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat._internal.env import data_root


def test_the_folder_you_name_wins_over_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_DATA_DIR", raising=False)
    assert data_root() == Path(".easycat")

    monkeypatch.setenv("EASYCAT_DATA_DIR", "/recordings")
    assert data_root() == Path("/recordings")
    assert data_root("/elsewhere") == Path("/elsewhere")
