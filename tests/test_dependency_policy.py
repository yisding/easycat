"""Rules for the dependencies in pyproject.toml, and one that ruff enforces."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pyproject() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _requirement(deps: list[str], name: str) -> str:
    for dep in deps:
        if Requirement(dep).name == name:
            return dep
    raise AssertionError(f"{name!r} not declared in {deps}")


def test_the_all_extra_installs_every_other_extra_that_it_can() -> None:
    extras = _pyproject()["project"]["optional-dependencies"]
    # ten-vad has a license that each user must accept. The two PydanticAI versions exclude
    # each other, and so do langchain-v0 and langchain.
    excluded = {"ten-vad", "pydantic-ai", "pydantic-ai-v2", "langchain-v0"}
    assert excluded <= set(extras)

    union: set[str] = set()
    for name, deps in extras.items():
        if name == "all" or name in excluded:
            continue
        union |= set(deps)

    assert set(extras["all"]) == union


def test_declared_dependency_floors() -> None:
    """The minimum-dependencies job in ci.yml installs exactly these floors."""
    project = _pyproject()["project"]
    extras = project["optional-dependencies"]

    assert _requirement(project["dependencies"], "httpx") == "httpx>=0.27"
    assert _requirement(project["dependencies"], "rich") == "rich>=13.8"
    assert _requirement(project["dependencies"], "typer") == "typer>=0.27.1"
    assert _requirement(project["dependencies"], "websockets") == "websockets>=14.0,<18"
    assert _requirement(extras["langchain"], "langchain-core") == ("langchain-core>=1.5.3,<2.0.0")
    assert _requirement(extras["langchain-v0"], "langchain-core") == (
        "langchain-core>=0.3.85,<1.0.0"
    )
    assert _requirement(extras["twilio"], "aiohttp") == "aiohttp>=3.13.3"


def test_ruff_bans_task_uncancel(tmp_path: Path) -> None:
    fixture = tmp_path / "qualified_uncancel.py"
    fixture.write_text(
        "import asyncio\n\nqualified_uncancel = asyncio.Task.uncancel\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--no-cache",
            "--config",
            str(REPO_ROOT / "pyproject.toml"),
            "--select",
            "TID251",
            str(fixture),
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "TID251" in result.stdout
    assert "easycat._internal.concurrency cancellation accounting" in result.stdout
