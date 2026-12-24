"""Release metadata and tag/version consistency guards."""

from __future__ import annotations

import importlib.metadata
import tomllib
from pathlib import Path

import pytest

import easycat
from scripts.check_release_tag import expected_release_tag, validate_release_tag

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_public_version_matches_installed_distribution_metadata() -> None:
    assert easycat.__version__ == importlib.metadata.version("easycat")
    assert "__version__" in dir(easycat)
    assert "__version__" not in easycat.__all__


def test_expected_release_tag_tracks_pyproject_version() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected = f"v{pyproject['project']['version']}"

    assert expected_release_tag() == expected
    assert validate_release_tag(expected) == expected


@pytest.mark.parametrize("tag", ["0.1.0", "v0.1.1", "release-0.1.0"])
def test_release_tag_rejects_nonmatching_names(tag: str) -> None:
    with pytest.raises(ValueError, match="does not match package version"):
        validate_release_tag(tag)
