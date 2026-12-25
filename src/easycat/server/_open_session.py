"""Give one caller of a server a session of their own."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from easycat.app import VoiceApp
    from easycat.session import Session

#: What ``per_session=`` takes: ``(app, transport)``, returning a changed app or a session
#: built with ``app.session(transport)``. It may be ``async``.
PerSession = Callable[[Any, Any], Any]


async def open_session(app: VoiceApp, per_session: PerSession | None, transport: Any) -> Session:
    """Build the session for the caller behind ``transport``, without starting it."""
    from easycat.app import VoiceApp

    if per_session is None:
        return app.session(transport)
    result = per_session(app, transport)
    if inspect.isawaitable(result):
        result = await result
    if isinstance(result, VoiceApp):
        return result.session(transport)
    if hasattr(result, "start") and hasattr(result, "stop"):
        return result
    raise TypeError(
        f"per_session returned {type(result).__name__!r}. Return app.replace(...) to change "
        "the app for this caller, or a session built with app.session(transport)."
    )
