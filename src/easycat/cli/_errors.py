"""What a command does when it cannot go on: a message, or JSON, and an exit code."""

from __future__ import annotations

import errno
import functools
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import typer

from easycat._internal.env import is_truthy
from easycat.cli._output import emit_json, error, stderr_console
from easycat.errors import EasyCatError

# ``easycat explain exit-codes`` says what the numbers mean. A code that is not here is 1.
_EXIT_CODES: dict[str, int] = {
    "EASYCAT_E101": 101,
    "EASYCAT_E102": 4,
    "EASYCAT_E103": 2,
    "EASYCAT_E104": 2,
    "EASYCAT_E105": 2,
    "EASYCAT_E202": 4,
    "EASYCAT_E203": 3,
    "EASYCAT_E205": 4,
    "EASYCAT_E210": 3,
    "EASYCAT_E404": 5,
    "EASYCAT_E501": 2,
}


class CommandError(Exception):
    """What was asked cannot be done, and no ``EASYCAT_Exxx`` code describes why.

    The message says what to do instead. ``fields`` are added to the JSON output.
    """

    def __init__(self, message: str, *, exit_code: int = 2, **fields: Any) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.fields = fields


@contextmanager
def explain_port_in_use() -> Iterator[None]:
    """Turn the error of a server whose port is taken into a :class:`CommandError`."""
    try:
        yield
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        raise CommandError(
            f"Cannot start: {error.strerror}. Stop the program that uses this port, "
            "or pass another --port."
        ) from error


def exit_code_for(code: str) -> int:
    """Return the exit code for an ``EASYCAT_Exxx``."""
    return _EXIT_CODES.get(code, 1)


def report_errors(command: str, function: Callable[..., None]) -> Callable[..., None]:
    """Wrap ``function``, so that an error becomes a message, or JSON, and an exit code."""

    @functools.wraps(function)
    def run(*args: Any, **options: Any) -> None:
        try:
            function(*args, **options)
        except (EasyCatError, CommandError) as problem:
            if is_truthy(os.getenv("EASYCAT_DEBUG")):
                stderr_console.print_exception()
            report = _print_json if options.get("json_output") else _print_text
            raise typer.Exit(report(command, problem)) from problem
        except KeyboardInterrupt:
            raise typer.Exit(130) from None

    return run


def _print_text(command: str, problem: EasyCatError | CommandError) -> int:
    if isinstance(problem, CommandError):
        error(str(problem))
        return problem.exit_code
    error(problem.message, code=problem.code, fix=problem.rendered_fix())
    return exit_code_for(problem.code)


def _print_json(command: str, problem: EasyCatError | CommandError) -> int:
    if isinstance(problem, CommandError):
        exit_code = problem.exit_code
        fields = {"message": str(problem), **problem.fields}
    else:
        exit_code = exit_code_for(problem.code)
        fields = {
            "code": problem.code,
            "message": problem.message,
            "fix": problem.rendered_fix(),
            "context": problem.context,
        }
    emit_json(command, status="error", exit_code=exit_code, **fields)
    return exit_code
