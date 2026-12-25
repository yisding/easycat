"""``easycat doctor`` — first-run environment verification.

Runs checks against the local environment (python, easycat, env vars,
provider reachability, onnxruntime, microphone, journal, disk)
and prints a Rich table.  Every failure row is tagged with its
``EASYCAT_Exxx`` code so the user (or their coding agent) can look up
the fix via ``easycat explain``.

With a bot file (``easycat doctor bot.py browser``) the rows about credentials
and backends give way to :meth:`easycat.VoiceApp.check` of that bot, so doctor
reports what ``easycat serve bot.py browser`` would stop at.

The ``production`` environment profile drops the local-microphone check
(server deployments have no mic) since those checks are only relevant to
the local-transport ``dev`` profile.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import typer
from rich.markup import escape
from rich.table import Table

from easycat._internal.env import temporary_environ
from easycat._provider_registry import credential_env_vars, provider_env_vars
from easycat.cli._bot_file import NoSuchBot, Place, load_voice_app
from easycat.cli._errors import cli_command
from easycat.cli._output import emit_command_error, emit_json, json_envelope, stderr_console
from easycat.cli.diagnose._env_checks import (
    _load_scaffold_requirements,
    _parse_env_file,
    check_env_vars,
    check_provider_reachability,
)
from easycat.cli.diagnose._host_checks import (
    _journal_dir,
    check_disk_space,
    check_easycat_version,
    check_journal_writable,
    check_microphone,
    check_onnxruntime,
    check_python_version,
)
from easycat.cli.diagnose._results import (
    PROBE_KINDS,
    CheckResult,
    FixResult,
    ScaffoldRequirements,
)

if TYPE_CHECKING:
    from easycat.app import VoiceApp

# ── Orchestration ────────────────────────────────────────────────


def _apply_safe_fixes(results: list[CheckResult]) -> list[FixResult]:
    """Apply narrow auto-fixes for failures marked safe to remediate.

    Returns a result for every attempted mutation. Only touches the
    journal directory today (``EASYCAT_E207``) because mkdir is the
    one class of fix that has no ambiguity, no user-data side effect,
    and no security implication.  Future entries here must meet the
    same bar.
    """
    path = _journal_dir()
    should_create = (
        any(
            result.name == "journal_writable" and result.code == "EASYCAT_E207"
            for result in results
        )
        and not path.exists()
    )
    if not should_create:
        return []
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return [
            FixResult(
                action="create_directory",
                target=str(path),
                status="failed",
                detail=str(exc),
            )
        ]
    return [
        FixResult(
            action="create_directory",
            target=str(path),
            status="applied",
            detail="created journal directory",
        )
    ]


def _apply_requested_fixes(
    results: list[CheckResult], run_checks: Callable[[], list[CheckResult]]
) -> tuple[list[CheckResult], list[FixResult]]:
    """Apply, report, and verify explicit ``--fix`` mutations."""
    fix_results = _apply_safe_fixes(results)
    for result in fix_results:
        target = escape(result.target)
        detail = escape(result.detail)
        stderr_console.print(f"[dim]--fix {result.status}: {result.action} {target} ({detail})[/]")
    if any(result.status == "applied" for result in fix_results):
        stderr_console.print("[dim]--fix: re-running checks after remediation.[/]")
        results = run_checks()
    elif not fix_results:
        stderr_console.print("[dim]--fix: no auto-remediatable issues found.[/]")
    return results, fix_results


def _run_bot_checks(app: VoiceApp, where: Place) -> list[CheckResult]:
    """Check one bot, and only the parts of this machine that it uses."""
    from easycat.cli.diagnose._bot_checks import check_bot

    results = [check_python_version(), check_easycat_version(), *check_bot(app, where)]
    if where == "local":
        results.append(check_microphone())
    return [*results, check_journal_writable(), check_disk_space()]


def _run_all_checks(
    only_provider: str | None,
    environment: str = "dev",
    scaffold: ScaffoldRequirements | None = None,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    results.append(check_python_version())
    results.append(check_easycat_version())
    if scaffold is not None:
        results.append(
            CheckResult(
                name="scaffold",
                status="ok",
                detail=(
                    f"{scaffold.template} ({len(scaffold.required_env)} required, "
                    f"{len(scaffold.optional_env)} optional env vars)"
                ),
            )
        )
    results.extend(check_env_vars(only_provider=only_provider, scaffold=scaffold))
    results.extend(check_provider_reachability(only_provider=only_provider, scaffold=scaffold))
    results.append(check_onnxruntime())
    # The local microphone is only meaningful for the dev profile's
    # local transport; server deployments (production) have no mic, so
    # running the probe there only produces a noisy, irrelevant skip.
    if environment != "production":
        results.append(check_microphone())
    results.append(check_journal_writable())
    results.append(check_disk_space())
    return results


def probe_summary(results: list[CheckResult]) -> dict[str, bool]:
    """Which probe classes actually ran, derived from the emitted rows."""
    emitted = {result.probe for result in results}
    return {kind: kind in emitted for kind in PROBE_KINDS}


def _doctor_usage_error(message: str, *, json_output: bool) -> NoReturn:
    emit_command_error("doctor", message, json_output=json_output)
    raise typer.Exit(2)


_STATUS_GLYPH = {"ok": "[green]✓[/]", "fail": "[red]✗[/]", "skip": "[dim]~[/]"}


def _validate_doctor_scope(
    *,
    environment: str,
    only_provider: str | None,
    target: str | None,
    provider_env: dict[str, str],
    json_output: bool,
) -> None:
    """Reject an unknown environment or provider, or two scopes at once (exit 2)."""
    if target is not None and only_provider is not None:
        _doctor_usage_error(
            "Name a bot file or a --provider, not both. For a bot file, doctor checks the "
            "providers that the bot uses.",
            json_output=json_output,
        )
    if environment not in {"dev", "production"}:
        _doctor_usage_error(
            f"Unknown --environment {environment!r}. Use 'dev' or 'production'.",
            json_output=json_output,
        )
    if only_provider is not None and only_provider not in provider_env:
        # A typo or mis-cased provider must fail loudly rather than fall
        # through to the generic checks and exit 0 — automation that
        # scopes doctor to one provider would otherwise treat the typo as
        # a green run.
        supported = ", ".join(sorted(provider_env))
        _doctor_usage_error(
            f"Unknown --provider {only_provider!r}. Supported: {supported}.",
            json_output=json_output,
        )


def _read_env_file(
    path: Path | None, *, scaffold: ScaffoldRequirements | None, has_target: bool
) -> dict[str, str]:
    """Return the variables of the file that this run of doctor may set."""
    if path is None:
        return {}
    allowed_names = set(credential_env_vars().values())
    if scaffold is not None:
        allowed_names.update(scaffold.required_env, scaffold.optional_env)
    if has_target:
        from easycat.cli.diagnose._bot_checks import SERVER_VARIABLES

        allowed_names |= SERVER_VARIABLES
    return _parse_env_file(path, allowed_names=allowed_names)


def _load_bot(target: str, json_output: bool) -> VoiceApp:
    try:
        return load_voice_app(target, command="doctor")
    except NoSuchBot as exc:
        _doctor_usage_error(str(exc), json_output=json_output)


def _selection(
    scaffold: ScaffoldRequirements | None, target: str | None, where: Place
) -> dict[str, Any]:
    """Say what narrowed the run, for the JSON envelope."""
    if target is not None:
        return {"selection": {"target": target, "where": where}}
    return {} if scaffold is None else {"selection": scaffold.as_dict()}


def _render_report(
    results: list[CheckResult],
    title: str,
    *,
    failed_fixes: int = 0,
) -> None:
    stderr_console.print(f"[bold]EasyCat doctor[/] — {escape(title)}")
    stderr_console.print()
    table = Table(show_header=False, box=None, padding=(0, 1))
    table.add_column(style="bold", no_wrap=True)
    table.add_column()
    table.add_column(overflow="fold")
    for r in results:
        glyph = _STATUS_GLYPH.get(r.status, "?")
        detail = escape(r.detail)
        if r.status == "fail":
            detail = f"[red]{detail}[/] [red]({escape(r.code)})[/]"
        table.add_row(glyph, escape(r.name), detail)
        if r.status == "fail" and r.fix:
            short = r.code.removeprefix("EASYCAT_")
            table.add_row(
                "",
                "",
                f"  [dim]Fix:[/] {escape(r.fix)}",
            )
            table.add_row(
                "",
                "",
                f"  [dim]Explain:[/] [cyan]easycat explain {escape(short)}[/]",
            )
    stderr_console.print(table)
    stderr_console.print()
    passed = sum(1 for r in results if r.status == "ok")
    failed = sum(1 for r in results if r.status == "fail")
    skipped = sum(1 for r in results if r.status == "skip")
    total = passed + failed + skipped
    if failed_fixes:
        fix_label = "fix" if failed_fixes == 1 else "fixes"
        stderr_console.print(
            f"[red]{failed} checks failed[/], [red]{failed_fixes} {fix_label} failed[/], "
            f"{passed} passed, {skipped} skipped (of {total})."
        )
    elif failed:
        stderr_console.print(
            f"[red]{failed} failed[/], {passed} passed, {skipped} skipped (of {total})."
        )
    else:
        stderr_console.print(f"[green]{passed} passed[/], {skipped} skipped (of {total}).")


@cli_command
def doctor(
    target: str | None = typer.Argument(
        None,
        metavar="TARGET",
        help="Check what this bot needs: path/to/bot.py or package.module, as for serve.",
    ),
    where: Place = typer.Argument("browser", metavar="WHERE", help="Where it would run."),
    environment: str = typer.Option(
        "dev",
        "--environment",
        help="Profile to check.  Choices: dev, production.",
    ),
    only_provider: str | None = typer.Option(
        None,
        "--provider",
        help="Only check this provider (e.g. --provider openai).",
    ),
    fix: bool = typer.Option(
        False,
        "--fix",
        help=(
            "Apply safe auto-fixes, then re-run checks. Currently only "
            "creates a missing journal directory (EASYCAT_E207)."
        ),
    ),
    env_file: Path | None = typer.Option(
        None,
        "--env-file",
        help="Load environment variables from a .env file before checks (for example, .env).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable output."),
) -> None:
    """Check credentials, extras, providers, audio backends, and local resources."""
    _validate_doctor_scope(
        environment=environment,
        only_provider=only_provider,
        target=target,
        provider_env=provider_env_vars(),
        json_output=json_output,
    )

    try:
        is_unscoped = only_provider is None and target is None
        scaffold = _load_scaffold_requirements() if is_unscoped else None
    except ValueError as exc:
        _doctor_usage_error(f"Invalid scaffold metadata: {exc}", json_output=json_output)

    try:
        env_values = _read_env_file(env_file, scaffold=scaffold, has_target=target is not None)
    except ValueError as exc:
        _doctor_usage_error(f"Invalid --env-file: {exc}", json_output=json_output)

    with temporary_environ(env_values):
        if target is None:
            run_checks = partial(
                _run_all_checks,
                only_provider=only_provider,
                environment=environment,
                scaffold=scaffold,
            )
        else:
            run_checks = partial(_run_bot_checks, _load_bot(target, json_output), where)
        results = run_checks()
        fix_results: list[FixResult] = []

        if fix:
            # ``--fix`` handles the narrow, safe remediations: creating the
            # journal directory (E207).  API-key and mic-permission fixes
            # stay manual — no CLI should be writing to ``~/.bashrc`` or
            # flipping macOS privacy prompts on the user's behalf.
            results, fix_results = _apply_requested_fixes(results, run_checks)

        failed_fixes = sum(result.status == "failed" for result in fix_results)
        failed = any(r.status == "fail" for r in results) or failed_fixes > 0
        if json_output:
            fields: dict[str, Any] = {"environment": environment}
            fields |= _selection(scaffold, target, where)
            fields["probes"] = probe_summary(results)
            fields["checks"] = [r.as_dict() for r in results]
            if fix:
                fields["fixes"] = [result.as_dict() for result in fix_results]
            emit_json(json_envelope("doctor", status="error" if failed else "ok", **fields))
        else:
            title = f"{target} in {where!r}" if target else f"{environment} profile"
            _render_report(results, title, failed_fixes=failed_fixes)

    raise typer.Exit(1 if failed else 0)


__all__: list[str] = ["doctor"]
