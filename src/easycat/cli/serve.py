"""``easycat serve`` — run the :class:`~easycat.VoiceApp` in a file or module."""

from __future__ import annotations

import errno
import importlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, NoReturn

import typer

from easycat._internal.env import is_truthy
from easycat.cli._errors import cli_command
from easycat.cli._output import emit_command_error
from easycat.errors import EasyCatError

_DEFAULT_ATTRIBUTE = "app"
_Place = Literal["browser", "local", "websocket", "webtransport", "twilio", "telnyx"]


def _fail(message: str) -> NoReturn:
    emit_command_error("serve", message, json_output=False)
    raise typer.Exit(2)


def _import_file(path: Path) -> ModuleType:
    """Import a script the way ``python path/to/bot.py`` would find its siblings."""
    if not path.is_file():
        _fail(
            f"No such file: {path}. Pass the path to the Python file that defines "
            "your VoiceApp, for example: easycat serve bot.py"
        )
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        _fail(f"{path} is not a Python file. Pass a .py file or a module name.")
    sys.path.insert(0, str(path.resolve().parent))
    module = importlib.util.module_from_spec(spec)
    sys.modules[path.stem] = module
    spec.loader.exec_module(module)
    return module


def _import_module(name: str) -> ModuleType:
    """Import a dotted module name, looking in the working directory first."""
    not_found = (
        f"No module named {name!r} in {os.getcwd()}. Pass a file path instead "
        "(easycat serve path/to/bot.py), or run the command from the project folder."
    )
    if not all(name.split(".")):  # "." or ".bot", which import_module does not accept
        _fail(not_found)
    sys.path.insert(0, os.getcwd())
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        # A missing import inside the target is the target's own error.
        if exc.name is None or not f"{name}.".startswith(f"{exc.name}."):
            raise
        _fail(not_found)


def load_voice_app(target: str) -> Any:
    """Import ``path/to/bot.py`` or ``package.module``, with an optional ``:attribute``."""
    from easycat.app import VoiceApp

    source, _, attribute = target.rpartition(":")
    if not source or not attribute.isidentifier():
        source, attribute = target, _DEFAULT_ATTRIBUTE

    is_file = source.endswith(".py") or "/" in source or os.sep in source
    module = _import_file(Path(source)) if is_file else _import_module(source)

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
        _fail(f"{problem} Try: easycat serve {source}:{others[0]}")
    _fail(f"{problem} Add this line at the top level: {attribute} = VoiceApp(agent=...)")


def _listen_options(where: _Place, host: str | None, port: int | None) -> dict[str, Any]:
    """Name ``--host`` and ``--port`` the way ``VoiceApp.run(where)`` does."""
    if where == "local" and (host is not None or port is not None):
        _fail("local uses this computer's microphone, so --host and --port do not apply.")
    options: dict[str, Any] = {"host": host, "port": port}
    if where in {"twilio", "telnyx"}:
        # Two listeners: --port is the public webhook, --host binds both.
        options = {"host": host, "http_host": host, "http_port": port}
    return {name: value for name, value in options.items() if value is not None}


def _settings_problem(exc: ValueError | OSError) -> str | None:
    """Say what to change when a setting stopped the server, or return ``None``."""
    if isinstance(exc, ValueError):
        return str(exc)  # VoiceApp checks its settings and names the fix itself
    if exc.errno == errno.EADDRINUSE:
        return (
            f"Cannot start: {exc.strerror}. Stop the program that uses this port, "
            "or pass another --port."
        )
    return None


@cli_command
def serve(
    target: str = typer.Argument(
        ...,
        metavar="TARGET",
        help=(
            "The file or module that defines your VoiceApp: path/to/bot.py or "
            f"package.module. Add :name when the variable is not called "
            f"'{_DEFAULT_ATTRIBUTE}'."
        ),
    ),
    where: _Place = typer.Argument("browser", metavar="WHERE", help="Where callers talk to it."),
    host: str | None = typer.Option(
        None,
        "--host",
        help=(
            "Address to listen on. A browser, websocket or webtransport server that "
            "other machines can reach needs EASYCAT_SERVE_TOKEN."
        ),
    ),
    port: int | None = typer.Option(
        None, "--port", "-p", help="Port to listen on (the webhook port for phone calls)."
    ),
) -> None:
    """Run the VoiceApp in a file or module. Press Ctrl+C to stop."""
    options = _listen_options(where, host, port)
    app = load_voice_app(target)
    if is_truthy(os.environ.get("EASYCAT_DEV")):
        app.dev = True
    try:
        app.run(where, **options)
    except EasyCatError:
        raise
    except ImportError as exc:
        # A missing extra carries its error code, and the message names the extra.
        code = getattr(exc, "code", None)
        if code is None:
            raise
        raise EasyCatError(code, str(exc), **getattr(exc, "context", {})) from exc
    except (ValueError, OSError) as exc:
        problem = _settings_problem(exc)
        if problem is None or os.environ.get("EASYCAT_DEBUG") == "1":
            raise
        _fail(problem)
