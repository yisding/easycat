"""Reading the process environment."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path


def is_truthy(value: str | None) -> bool:
    """Whether an environment variable says yes: ``1``, ``true``, ``yes`` or ``on``.

    Every on/off variable is read with this. A typing mistake counts as no, because some
    of these variables switch on something sensitive.
    """
    return value is not None and value.strip().lower() in ("1", "true", "yes", "on")


def is_interactive_terminal() -> bool:
    """Whether this process looks like an interactive developer terminal.

    Requires stderr to be a TTY and ``CI`` to be unset/falsy. A daemonised
    server, a CI runner, or a piped process should never have a browser tab
    opened for it.
    """
    if is_truthy(os.getenv("CI")):
        return False
    try:
        return bool(sys.stderr.isatty())
    except (AttributeError, ValueError):
        # A replaced/closed stderr stream is treated as non-interactive.
        return False


@contextmanager
def temporary_environ(overrides: Mapping[str, str]) -> Iterator[None]:
    """Apply *overrides* to ``os.environ`` for the duration of the block."""
    previous = {name: os.environ.get(name) for name in overrides}
    try:
        os.environ.update(overrides)
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def data_root(data_dir: str | Path | None = None) -> Path:
    """Return the folder of the journals, their audio and the recordings."""
    return Path(data_dir or os.environ.get("EASYCAT_DATA_DIR") or ".easycat")
