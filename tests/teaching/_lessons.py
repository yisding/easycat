"""Use the scripts of the ladder in a test: import one, or run a command that it prints."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from typer.testing import CliRunner

from easycat.cli._app import _register_commands, app

TEACHING = Path(__file__).resolve().parents[2] / "docs" / "teaching"


def load_script(path: Path) -> ModuleType:
    """Return the script as a module, without running its ``main()``.

    It can import the scripts next to it, as it can when you run it. Its OpenAI client is
    a stand-in, so that a test needs neither the package nor a key.
    """
    name = f"lesson_{path.parent.name}_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up there

    names = {"openai", *(script.stem for script in path.parent.glob("*.py"))}
    before = {name: sys.modules.pop(name) for name in names if name in sys.modules}
    sys.modules["openai"] = SimpleNamespace(AsyncOpenAI=object)  # type: ignore[assignment]
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(before)
    return module


def run_printed_command(command: list[str]) -> str:
    """Run an ``uv run easycat ...`` command that a lesson prints, and return its output."""
    assert command[:3] == ["uv", "run", "easycat"]
    _register_commands()
    result = CliRunner().invoke(app, command[3:])
    assert result.exit_code == 0, result.output
    return result.output
