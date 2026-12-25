"""Build one conversation from a ``VoiceApp``."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from easycat._internal.logging import warn_once
from easycat._internal.session_id import validate_session_id
from easycat.errors import EasyConfigError
from easycat.session._build import build
from easycat.session._resolve import (
    Problem,
    factories,
    raise_problems,
    resolve,
    unusable_factories,
)

if TYPE_CHECKING:
    from easycat.app import VoiceApp
    from easycat.session import Session

logger = logging.getLogger("easycat.app")


def new_session(app: VoiceApp, where: Any, *, session_id: str | None = None) -> Session:
    """Build a session that talks through ``where``, or raise what stops it.

    The factories are called first, so every choice is made for the parts themselves:
    whether this STT ends turns, or which audio format this TTS returns.
    """
    if session_id is not None:
        try:
            validate_session_id(session_id)
        except ValueError as error:
            raise EasyConfigError(str(error)) from error
    resolved = resolve(with_parts(app, where), where)
    raise_problems(resolved.problems, "This bot cannot start:")
    log_warnings(resolved.problems)
    return build(resolved, session_id=session_id)


def with_parts(app: VoiceApp, where: Any) -> VoiceApp:
    """Call each factory of ``app``, and return the app with the parts they made."""
    raise_problems(unusable_factories(app, where), "This bot cannot start:")
    parts = {}
    for name, factory in factories(app, where).items():
        try:
            parts[name] = factory()
        except Exception as error:
            error.add_note(f"This happened while VoiceApp called {name}= for a new conversation.")
            raise
    return app.replace(**parts) if parts else app


def log_warnings(problems: tuple[Problem, ...]) -> None:
    """Log the settings that do not fit together, although the bot runs with them."""
    for problem in problems:
        if problem.is_warning and problem.kind == "settings":
            warn_once(logger, "%s", problem)
