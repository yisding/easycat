"""Doctor checks on one bot: what ``easycat serve`` would say before it runs it."""

from __future__ import annotations

from collections.abc import Iterator

from easycat._internal.auth import EASYCAT_SERVE_TOKEN_ENV
from easycat._launch.check import credentials_used
from easycat._launch.places import find_place
from easycat._provider_registry import credential_env_vars
from easycat.app import VoiceApp
from easycat.cli._bot_file import Place
from easycat.cli.diagnose._env_checks import check_provider_reachability
from easycat.cli.diagnose._results import CheckResult
from easycat.errors import EasyConfigError
from easycat.session._resolve import Problem
from easycat.telephony.telnyx_server import TelnyxServerConfig
from easycat.telephony.twilio_server import TwilioServerConfig

#: The variables, besides the API keys, that ``--env-file`` may set for a bot.
SERVER_VARIABLES = {
    EASYCAT_SERVE_TOKEN_ENV,
    *TwilioServerConfig._variables.values(),
    *TelnyxServerConfig._variables.values(),
}


def check_bot(app: VoiceApp, where: Place) -> Iterator[CheckResult]:
    """Yield a row for each part of the bot, and for each thing that it lacks."""
    check = app.check(where)
    wrong = {problem.setting for problem in (*check.problems, *check.warnings)}
    for name, part in check.parts.items():
        if name not in wrong and part != "off":
            yield CheckResult(name=name, status="ok", detail=part)
    for problem in check.problems:
        yield _problem_row(problem, where, status="fail")
    for warning in check.warnings:
        yield _problem_row(warning, where, status="skip")
    if check.parts:
        variables = credentials_used(app, find_place(where, {}))
        for provider, variable in credential_env_vars().items():
            if variable in variables:
                yield from check_provider_reachability(provider)


def _problem_row(problem: Problem, where: Place, *, status: str) -> CheckResult:
    error = problem.error
    # A settings error says in its message what to do.
    fix = "" if isinstance(error, EasyConfigError) else error.rendered_fix()
    return CheckResult(
        name=where if problem.setting == "where" else problem.setting,
        status=status,
        detail=str(problem),
        requirement="optional" if problem.is_warning else "required",
        code="" if problem.is_warning else error.code,
        fix=fix or "",
        field=error.context.get("var", ""),
    )
