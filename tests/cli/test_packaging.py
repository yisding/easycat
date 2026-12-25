"""The wheel and the source distribution contain what they must, and nothing else."""

from __future__ import annotations

import email
import tarfile
import zipfile
from email.message import Message
from pathlib import Path

import pytest

import easycat
from easycat.cli.scaffold._templates import TEMPLATES, template_files
from scripts.check_wheel_size import MAX_WHEEL_BYTES
from tests._release_artifacts import release_artifact_offenders
from tests._wheel_build import build_sdist, build_wheel

pytestmark = pytest.mark.integration_local


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build easycat's wheel once and return its path."""
    return build_wheel(tmp_path_factory.mktemp("wheel"))


@pytest.fixture(scope="module")
def built_sdist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build easycat's sdist once and return its path."""
    return build_sdist(tmp_path_factory.mktemp("sdist"))


def _wheel_members(wheel_path: Path) -> list[str]:
    with zipfile.ZipFile(wheel_path) as zf:
        return zf.namelist()


def _sdist_members(sdist_path: Path) -> list[str]:
    with tarfile.open(sdist_path, "r:gz") as tf:
        return tf.getnames()


def _wheel_metadata(wheel_path: Path) -> Message:
    with zipfile.ZipFile(wheel_path) as zf:
        metadata_name = next(
            name for name in zf.namelist() if name.endswith(".dist-info/METADATA")
        )
        return email.message_from_bytes(zf.read(metadata_name))


def test_wheel_stays_within_deliberate_size_budget(built_wheel: Path) -> None:
    assert built_wheel.stat().st_size <= MAX_WHEEL_BYTES


def test_wheel_ships_every_template_file(built_wheel: Path) -> None:
    """A build backend leaves out files like ``.env.example`` unless it is told to keep them."""
    package = Path(easycat.__file__).parents[1]
    expected = {
        file.relative_to(package).as_posix()
        for name in TEMPLATES
        for file in template_files(name).values()
    }

    assert expected - set(_wheel_members(built_wheel)) == set()


def test_wheel_ships_cli_entry_point(built_wheel: Path) -> None:
    """``[project.scripts] easycat = "easycat.cli:main"`` must land."""
    members = _wheel_members(built_wheel)
    # The metadata record is in the RECORD / METADATA files; simplest
    # check: the cli package is present.
    assert any(m.startswith("easycat/cli/") for m in members)
    # And the top-level entry point file exists.
    assert "easycat/cli/__init__.py" in members
    assert "easycat/cli/_app.py" in members


def test_wheel_metadata_is_useful_for_package_indexes(built_wheel: Path) -> None:
    """Release artifacts should be understandable before users read the README."""
    metadata = _wheel_metadata(built_wheel)

    assert metadata["Name"] == "easycat"
    assert metadata["Requires-Python"] == ">=3.11"
    assert metadata["Author"] == "EasyCat contributors"
    assert metadata.get_all("Project-URL") == [
        "Documentation, https://yisding.github.io/easycat/",
        "Issues, https://github.com/yisding/easycat/issues",
        "Repository, https://github.com/yisding/easycat",
    ]
    assert metadata.get_all("Keywords") == [
        "agent-framework,speech-to-text,telephony,text-to-speech,voice-agents,webrtc"
    ]
    classifiers = set(metadata.get_all("Classifier") or [])
    assert {
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "Programming Language :: Python :: 3 :: Only",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Programming Language :: Python :: 3.14",
        "Programming Language :: Python :: 3.15",
        "Topic :: Multimedia :: Sound/Audio :: Speech",
        "Typing :: Typed",
    } <= classifiers


def test_wheel_does_not_ship_local_generated_or_secret_artifacts(built_wheel: Path) -> None:
    """Ignored local artifacts under ``src/`` must not leak into release wheels."""
    members = _wheel_members(built_wheel)
    offenders = release_artifact_offenders(members)

    assert not offenders, "wheel should not ship cache/workspace/generated/secret artifacts: " + (
        ", ".join(offenders)
    )


def test_sdist_does_not_ship_local_generated_or_secret_artifacts(built_sdist: Path) -> None:
    """Ignored local artifacts must not leak into source distributions."""
    members = _sdist_members(built_sdist)
    offenders = release_artifact_offenders(members)

    assert not offenders, "sdist should not ship cache/workspace/generated/secret artifacts: " + (
        ", ".join(offenders)
    )
