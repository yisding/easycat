"""Checks on one bot: what ``easycat serve`` would stop at."""

from __future__ import annotations

from collections.abc import Iterator

from easycat._launch.check import credentials_used
from easycat._launch.places import find_place
from easycat.cli._bot_file import Bot, load_voice_app
from easycat.cli._errors import CommandError
from easycat.cli.diagnose._env_checks import check_reachability, check_variable
from easycat.cli.diagnose._results import CheckResult, Status
from easycat.errors import EasyConfigError
from easycat.redaction import redact_text
from easycat.session._resolve import Problem


def check_bot(bot: Bot) -> Iterator[CheckResult]:
    """Yield a row for each part of the bot, for its variables, and for each thing it lacks."""
    try:
        app = load_voice_app(bot.target, command="doctor")
        check = app.check(bot.where)
    except CommandError:
        raise
    except (Exception, SystemExit) as error:  # noqa: BLE001 the bot's own code can raise anything
        yield CheckResult(
            "bot",
            "fail",
            f"{bot.target} cannot start: {type(error).__name__}: {redact_text(str(error))}",
            fix=f"`easycat serve {bot.target} {bot.where}` stops there too, and shows the line.",
        )
        for variable in bot.required_env:
            yield check_variable(variable, required=True)
        return

    # Without parts, a setting is so wrong that nobody can tell which providers there are.
    keys = credentials_used(app, find_place(bot.where, {})) if check.parts else set()
    variables = dict.fromkeys([*bot.required_env, *sorted(keys)])
    problems = [
        problem
        for problem in (*check.problems, *check.warnings)
        # A missing key gets one row, however many providers use it.
        if problem.error.context.get("var") not in variables
    ]
    wrong = {problem.setting for problem in problems}
    for name, part in check.parts.items():
        if name not in wrong and part != "off":
            yield CheckResult(name, "ok", part)
    for variable in variables:
        # A problem that names the variable says more about it.
        if not any(variable in str(problem) for problem in problems):
            yield check_variable(variable, required=True)
    for problem in problems:
        yield _problem_row(problem, bot, status="skip" if problem.is_warning else "fail")
    yield from check_reachability(variables, required=True)


def _problem_row(problem: Problem, bot: Bot, *, status: Status) -> CheckResult:
    error = problem.error
    return CheckResult(
        name=bot.where if problem.setting == "where" else problem.setting,
        status=status,
        detail=str(problem),
        requirement="optional" if problem.is_warning else "required",
        code="" if problem.is_warning else error.code,
        # A settings error says in its message what to do.
        fix="" if isinstance(error, EasyConfigError) else error.rendered_fix() or "",
        field=error.context.get("var", ""),
    )
