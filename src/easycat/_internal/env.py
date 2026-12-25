"""Reading the process environment.

:func:`is_truthy` is the single source of truth for interpreting an env-var
string as a boolean flag. All flag readers (``EASYCAT_DEV``, ``EASYCAT_EMERGENCY_EXPORT``,
``EASYCAT_DEBUGGER_DISABLE``, ``EASYCAT_CAPTURE_AEC_REFERENCE``, …) route
their opt-in decision through :func:`is_truthy` so ``"0"``/``"false"``/``"no"``/
``"off"`` are consistently falsy and any other non-empty value is truthy.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path


def is_truthy(value: str | None) -> bool:
    """Interpret an env-var string as a boolean opt-in flag."""
    if value is None:
        return False
    return value.strip().lower() not in ("", "0", "false", "no", "off")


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
