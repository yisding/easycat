from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from tests.contracts.provider_surface_matrix import (
    PROVIDER_SURFACE_CONTRACTS,
    missing_registered_provider_surfaces,
)

pytestmark = pytest.mark.contract
REPO_ROOT = Path(__file__).resolve().parents[2]


def test_every_built_in_vad_and_transport_has_a_row() -> None:
    assert not missing_registered_provider_surfaces()


def test_every_required_extra_exists() -> None:
    """The nightly job would import nothing for an extra that is misspelled here."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    required = {row.required_extra for row in PROVIDER_SURFACE_CONTRACTS} - {None}
    assert required <= set(pyproject["project"]["optional-dependencies"])
