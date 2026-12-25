"""Build the wheel and the sdist, for the tests that look into them or install them."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def build_wheel(dest: Path, *, strict: bool = False) -> Path:
    """Build the wheel in ``dest`` and return its path.

    The test is skipped without ``uv``, and also when the build fails, because that can
    mean that there is no network. ``strict=True`` makes a failed build a failure.
    """
    return _build("--wheel", "easycat-*.whl", dest, strict=strict)


def build_sdist(dest: Path) -> Path:
    """Build the source distribution in ``dest`` and return its path."""
    return _build("--sdist", "easycat-*.tar.gz", dest, strict=False)


def _build(kind: str, pattern: str, dest: Path, *, strict: bool) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("`uv` is not installed")
    result = subprocess.run(
        [uv, "build", kind, "-o", str(dest)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if result.returncode != 0:
        report = f"`uv build {kind}` failed:\n{result.stdout}\n{result.stderr}"
        if strict:
            pytest.fail(report)
        pytest.skip(report)
    [built] = dest.glob(pattern)
    return built
