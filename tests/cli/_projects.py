"""Projects as ``easycat init`` writes them, for tests that look inside one."""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from easycat.cli.scaffold._render import render_project
from easycat.cli.scaffold._schema import InitConfig
from easycat.cli.scaffold._source import EasyCatSource

_NETGUARD = Path(__file__).parents[1] / "_netguard"


def render(template: str, **choices: Any) -> dict[str, str]:
    """Return the files of a project that is called ``demo``."""
    return render_project(InitConfig(template, **choices), "demo", EasyCatSource())


def write(folder: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    return folder


class SdkAgent:
    """An agent of an SDK that is not installed here."""

    def __init__(self, *_args: Any, **settings: Any) -> None:
        self.settings = settings


def _sdk_module(name: str, **contents: Any) -> ModuleType:
    module = ModuleType(name)
    vars(module).update(contents)
    return module


def load_agent_py(
    project: Path, monkeypatch: pytest.MonkeyPatch, *, run_name: str = "agent"
) -> dict[str, Any]:
    """Run ``agent.py`` as ``import agent`` does, and return its names.

    The agent SDKs are replaced, so this works without them. The names that the project
    registers or imports are gone after the test.
    """
    from easycat import stt, tts, vad

    for stage in (stt, tts, vad):
        catalog = stage.factory._CATALOG
        monkeypatch.setattr(catalog, "specs", dict(catalog.specs))
    fakes = {
        "agents": _sdk_module("agents", Agent=SdkAgent, function_tool=lambda tool: tool),
        "pydantic_ai": _sdk_module("pydantic_ai", Agent=SdkAgent),
        "pydantic_ai.models": _sdk_module("pydantic_ai.models", Model=object),
    }
    for name, module in fakes.items():
        monkeypatch.setitem(sys.modules, name, module)
    for file in project.glob("*.py"):
        monkeypatch.delitem(sys.modules, file.stem, raising=False)
    monkeypatch.syspath_prepend(str(project))
    try:
        return runpy.run_path(str(project / "agent.py"), run_name=run_name)
    finally:
        for file in project.glob("*.py"):
            sys.modules.pop(file.stem, None)


def offline_env(**variables: str) -> dict[str, str]:
    """Return an environment in which Python programs reach this computer only."""
    return {**os.environ, "PYTHONPATH": str(_NETGUARD), **variables}


def assert_offline(env: dict[str, str], python: Path | str = sys.executable) -> None:
    """Check that ``python`` loads the guard. ``-I``, for one, would switch it off."""
    code = "import socket; socket.create_connection(('example.com', 443), timeout=2)"
    refused = run([python, "-c", code], env=env)
    assert refused.returncode != 0
    assert "easycat test guard: outbound network blocked" in refused.stderr


def run(
    command: list[Any], cwd: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a program and keep what it prints."""
    return subprocess.run(
        [str(part) for part in command],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def assert_succeeds(
    command: list[Any], cwd: Path | None = None, env: dict[str, str] | None = None
) -> str:
    """Run a program that must succeed, and return what it prints on stdout."""
    done = run(command, cwd=cwd, env=env)
    assert done.returncode == 0, f"{command}\n{done.stdout}\n{done.stderr}"
    return done.stdout
