"""Where EasyCat writes for people, and when it uses color."""

from __future__ import annotations

import os
import sys
from typing import TextIO

from rich.console import Console

from easycat._internal.env import is_truthy


def color_enabled(stream: TextIO) -> bool:
    """Return whether ``stream`` gets color: only a terminal, and not with NO_COLOR or CI set."""
    if os.getenv("NO_COLOR") or is_truthy(os.getenv("CI")):
        return False
    return stream.isatty()


def make_console(*, stderr: bool = False) -> Console:
    """Make a console for stdout or stderr. It decides on color now, not at each line."""
    color = color_enabled(sys.stderr if stderr else sys.stdout)
    return Console(stderr=stderr, force_terminal=color, no_color=not color)


# Messages to people go to stderr, so that stdout holds only what a script may capture.
feedback_console = make_console(stderr=True)
