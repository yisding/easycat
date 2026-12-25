"""Reading a ``.env`` file. Only the commands do this: the library never reads files."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated

import typer

from easycat.cli._errors import CommandError

EnvFile = Annotated[
    Path | None,
    typer.Option("--env-file", help="Read the variables in this file, instead of ./.env."),
]

_LINE = re.compile(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)")
# A value in quotes, with nothing after it but a comment.
_QUOTED = re.compile(r"""(?:"((?:[^"\\]|\\.)*)"|'([^']*)')\s*(?:#.*)?""")


def read_env_file(path: Path | None) -> dict[str, str]:
    """Return the variables that ``path`` sets and the environment does not.

    Without a path it reads ``.env`` in the current folder, if there is one.
    """
    if path is None:
        path = Path(".env")
        if not path.is_file():
            return {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise CommandError(f"Cannot read {path}: {error}") from error
    variables = {}
    for number, line in enumerate(lines, start=1):
        text = line.strip()
        if text and not text.startswith("#"):
            name, value = _parse(text, f"{path}, line {number}")
            variables[name] = value
    return {name: value for name, value in variables.items() if name not in os.environ}


def _parse(text: str, where: str) -> tuple[str, str]:
    """Return the name and the value of one line. No error repeats the line: it can be a key."""
    line = _LINE.fullmatch(text)
    if line is None:
        raise CommandError(f"{where}: this is not NAME=VALUE.")
    name, value = line.groups()
    if value[:1] not in ("'", '"'):
        # A # belongs to the value, unless there is a space before it.
        return name, re.split(r"(?:^|\s)#", value, maxsplit=1)[0].rstrip()
    quoted = _QUOTED.fullmatch(value)
    if quoted is None:
        raise CommandError(f"{where}: the value of {name} has no closing quote, or text after it.")
    double, single = quoted.groups()
    return name, single if double is None else re.sub(r'\\(["\\])', r"\1", double)
