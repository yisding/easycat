"""Find the ``VoiceApp`` in a file or module that the user names."""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from easycat.app import VoiceApp

DEFAULT_ATTRIBUTE = "app"

#: Where ``easycat serve`` can run a bot, and ``easycat doctor`` can check one.
Place = Literal["browser", "local", "text", "websocket", "webtransport", "twilio", "telnyx"]


class NoSuchBot(Exception):
    """There is no app where the user pointed. The message says what to type instead."""


def _import_file(path: Path, command: str) -> ModuleType:
    """Import a script the way ``python path/to/bot.py`` would find its siblings."""
    if not path.is_file():
        raise NoSuchBot(
            f"No such file: {path}. Pass the path to the Python file that defines "
            f"your VoiceApp, for example: easycat {command} bot.py"
        )
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise NoSuchBot(f"{path} is not a Python file. Pass a .py file or a module name.")
    sys.path.insert(0, str(path.resolve().parent))
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


def _import_module(name: str, command: str) -> ModuleType:
    """Import a dotted module name, looking in the working directory first."""
    not_found = (
        f"No module named {name!r} in {os.getcwd()}. Pass a file path instead "
        f"(easycat {command} path/to/bot.py), or run the command from the project folder."
    )
    if not all(name.split(".")):  # "." or ".bot", which import_module does not accept
        raise NoSuchBot(not_found)
    sys.path.insert(0, os.getcwd())
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        # A missing import inside the target is the target's own error.
        if exc.name is None or not f"{name}.".startswith(f"{exc.name}."):
            raise
        raise NoSuchBot(not_found) from None


def load_voice_app(target: str, *, command: str) -> VoiceApp:
    """Import ``path/to/bot.py`` or ``package.module``, with an optional ``:attribute``.

    ``command`` is the ``easycat`` command to suggest when ``target`` is wrong.
    """
    from easycat.app import VoiceApp

    source, _, attribute = target.rpartition(":")
    if not source or not attribute.isidentifier():
        source, attribute = target, DEFAULT_ATTRIBUTE

    is_file = source.endswith(".py") or "/" in source or os.sep in source
    module = _import_file(Path(source), command) if is_file else _import_module(source, command)

    found = getattr(module, attribute, None)
    if isinstance(found, VoiceApp):
        return found
    problem = (
        f"{source}:{attribute} is not a VoiceApp. Its type is {type(found).__name__}."
        if hasattr(module, attribute)
        else f"{source} has no attribute {attribute!r}."
    )
    others = [name for name, value in vars(module).items() if isinstance(value, VoiceApp)]
    if others:
        raise NoSuchBot(f"{problem} Try: easycat {command} {source}:{others[0]}")
    raise NoSuchBot(f"{problem} Add this line at the top level: {attribute} = VoiceApp(agent)")
