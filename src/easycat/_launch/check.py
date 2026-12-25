"""Find what stops an app from running in a place, without opening anything."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from easycat.errors import EasyCatError, EasyConfigError
from easycat.server.config import ServerConfig
from easycat.session._resolve import Problem, describe, resolve

if TYPE_CHECKING:
    from easycat.app import VoiceApp
    from easycat.server._open_session import PerSession

#: What ``per_session`` can put right for each caller.
_LEFT_TO_PER_SESSION = ("missing-agent", "not-shareable")


def look_over(
    app: VoiceApp, place: Any, per_session: PerSession | None
) -> tuple[dict[str, str], tuple[Problem, ...]]:
    """Return the parts of a session at ``place``, and what is wrong with them.

    The factories of the app are not called, because one of them may open something.
    """
    is_server = isinstance(place, ServerConfig)
    problems = list(place.problems()) if is_server else []
    try:
        resolved = resolve(app, _connection(place), shared=is_server)
    except (EasyCatError, ValueError) as error:
        # A setting that is wrong everywhere, such as a provider that does not exist.
        if not isinstance(error, EasyCatError):
            error = EasyConfigError(str(error))
        return {}, (*problems, Problem("settings", "app", error))
    problems += resolved.problems
    if per_session is not None:
        problems = [problem for problem in problems if problem.kind not in _LEFT_TO_PER_SESSION]
    return describe(resolved), tuple(problems)


def credentials_used(app: VoiceApp, place: Any) -> set[str]:
    """Return the environment variables that the app's providers read their keys from."""
    keyless = resolve(app, _connection(place), environ={})
    return {
        problem.error.context["var"]
        for problem in keyless.problems
        if problem.kind == "missing-key"
    }


def _connection(place: Any) -> Any:
    """Return what one session at ``place`` talks through."""
    return place.transport_config() if isinstance(place, ServerConfig) else place
