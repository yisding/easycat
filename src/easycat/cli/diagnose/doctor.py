"""``easycat doctor`` — first-run environment verification.

Runs checks against the local environment (python, easycat, env vars,
provider reachability, onnxruntime, audio resampling, microphone, journal, disk)
and prints a Rich table.  Every failure row is tagged with its
``EASYCAT_Exxx`` code so the user (or their coding agent) can look up
the fix via ``easycat explain``.

The ``production`` environment profile drops the local-microphone check
(server deployments have no mic) since those checks are only relevant to
the local-transport ``dev`` profile.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import typer
from rich.markup import escape
from rich.table import Table

from easycat._env import temporary_environ
from easycat.cli._errors import cli_command
from easycat.cli._output import emit_command_error, emit_json, json_envelope, stderr_console
from easycat.cli.diagnose._env_checks import (
    _load_scaffold_requirements,
    _parse_env_file,
    _provider_env,
    _scoped_provider_env,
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
    check_resampling_backend,
    check_selected_backends,
    check_selected_extras,
    check_selection_defects,
)
from easycat.cli.diagnose._requirements import (
    SelectedApp,
    selected_app_from_scaffold,
)
from easycat.cli.diagnose._results import (
    PROBE_KINDS,
    CheckResult,
    FixResult,
    ScaffoldRequirements,
)

if TYPE_CHECKING:
    from easycat.project.manifest import ProjectManifest
    from easycat.project.schema import VoiceProfile


# ── Individual checks ─────────────────────────────────────────────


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
    results: list[CheckResult],
    *,
    only_provider: str | None,
    environment: str,
    selected: SelectedApp | None,
) -> tuple[list[CheckResult], list[FixResult]]:
    """Apply, report, and verify explicit ``--fix`` mutations."""
    fix_results = _apply_safe_fixes(results)
    for result in fix_results:
        target = escape(result.target)
        detail = escape(result.detail)
        stderr_console.print(f"[dim]--fix {result.status}: {result.action} {target} ({detail})[/]")
    if any(result.status == "applied" for result in fix_results):
        stderr_console.print("[dim]--fix: re-running checks after remediation.[/]")
        results = _run_all_checks(
            only_provider=only_provider,
            environment=environment,
            selected=selected,
        )
    elif not fix_results:
        stderr_console.print("[dim]--fix: no auto-remediatable issues found.[/]")
    return results, fix_results


def _run_all_checks(
    only_provider: str | None,
    environment: str = "dev",
    selected: SelectedApp | None = None,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    results.append(check_python_version())
    results.append(check_easycat_version())
    if selected is not None and selected.template is not None:
        results.append(
            CheckResult(
                name="scaffold",
                status="ok",
                detail=(
                    f"{selected.template} ({len(selected.required_env)} required, "
                    f"{len(selected.optional_env)} optional env vars)"
                ),
            )
        )
    results.extend(check_selection_defects(selected))
    results.extend(check_env_vars(only_provider=only_provider, selected=selected))
    results.extend(check_selected_extras(selected))
    results.extend(check_selected_backends(selected))
    results.extend(check_provider_reachability(only_provider=only_provider, selected=selected))
    results.append(check_onnxruntime())
    results.append(check_resampling_backend())
    # The local microphone is only meaningful for the dev profile's
    # local transport; server deployments (production) have no mic, so
    # running the probe there only produces a noisy, irrelevant skip. A
    # selected profile whose transport declares no ``microphone`` capability
    # (every browser/server/phone transport) does not need one either.
    if environment != "production" and (selected is None or selected.requires_microphone):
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
    provider_env: dict[str, str],
    manifest_mode: bool,
    json_output: bool,
) -> None:
    """Reject the three incompatible/unknown scoping requests (exit 2 each)."""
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
    if manifest_mode and only_provider is not None:
        _doctor_usage_error(
            "--provider cannot be combined with --manifest/--profile; the profile "
            "already selects which providers are checked.",
            json_output=json_output,
        )


def _resolve_selected_app(
    *,
    loaded: tuple[ProjectManifest, VoiceProfile] | None,
    scaffold: ScaffoldRequirements | None,
    profile: str,
) -> SelectedApp | None:
    """Derive the ``SelectedApp`` for this run (called INSIDE ``temporary_environ``).

    The environment snapshot is taken here so a ``--env-file`` value is visible
    to the planner, and the manifest pair is the one loaded before the
    allow-list was built — the file is never read twice.
    """
    if loaded is None:
        return selected_app_from_scaffold(scaffold) if scaffold is not None else None
    from easycat.cli.diagnose._requirements import selected_app_from_manifest

    project_manifest, voice_profile = loaded
    return selected_app_from_manifest(
        project_manifest,
        voice_profile,
        profile,
        environ=dict(os.environ),
        scaffold=scaffold,
    )


def _render_report(
    results: list[CheckResult],
    profile: str,
    *,
    failed_fixes: int = 0,
    selected: SelectedApp | None = None,
) -> None:
    # NOTE ``profile`` here is the ENVIRONMENT profile (dev/production); the
    # selected VOICE profile is read off ``selected``.
    header = f"[bold]EasyCat doctor[/] — {profile} profile"
    if selected is not None and selected.profile is not None:
        location = escape(selected.manifest_path or "easycat.toml")
        header += f" · {location} {escape(f'[voice.{selected.profile}]')}"
    stderr_console.print(header)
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
        row_name = f"{r.name} ({r.role})" if r.role else r.name
        table.add_row(glyph, escape(row_name), detail)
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
    manifest: str | None = typer.Option(
        None,
        "--manifest",
        help=(
            "Diagnose this easycat.toml's selected profile (defaults to "
            "EASYCAT_MANIFEST or ./easycat.toml). Resolution is static: the "
            "profile's application module is never imported or run."
        ),
    ),
    profile: str | None = typer.Option(
        None,
        "--profile",
        help=(
            "Voice profile to diagnose: the name after 'voice.' (for example, "
            "default). Implies manifest discovery."
        ),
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
    manifest_mode = manifest is not None or profile is not None
    selected_profile = profile or "default"
    provider_env = _provider_env()
    _validate_doctor_scope(
        environment=environment,
        only_provider=only_provider,
        provider_env=_scoped_provider_env(),
        manifest_mode=manifest_mode,
        json_output=json_output,
    )

    try:
        scaffold = _load_scaffold_requirements() if only_provider is None else None
    except ValueError as exc:
        _doctor_usage_error(f"Invalid scaffold metadata: {exc}", json_output=json_output)

    allowed_env_names = set(provider_env.values())
    if scaffold is not None:
        allowed_env_names.update(scaffold.required_env)
        allowed_env_names.update(scaffold.optional_env)

    loaded: tuple[ProjectManifest, VoiceProfile] | None = None
    if manifest_mode:
        # Load the manifest ONCE, here, and keep the pair. Two reasons this must
        # happen before ``_parse_env_file``: (a) the manifest's own reference
        # vars have to widen the --env-file allow-list, or a token supplied only
        # through `.env` would be dropped; (b) building the plan must happen
        # INSIDE ``temporary_environ`` so --env-file values are visible to the
        # planner snapshot, and re-loading the file there would read it twice.
        # E601/E602/E104 propagate -> the same code and exit as `easycat plan`.
        from easycat.cli.diagnose._requirements import reference_var_names
        from easycat.planning.selection import load_selected_profile

        loaded = load_selected_profile(manifest, profile=selected_profile)
        allowed_env_names |= reference_var_names(loaded[0], profile=selected_profile)
    try:
        env_values = (
            _parse_env_file(env_file, allowed_names=allowed_env_names)
            if env_file is not None
            else {}
        )
    except ValueError as exc:
        _doctor_usage_error(f"Invalid --env-file: {exc}", json_output=json_output)

    with temporary_environ(env_values):
        selected = _resolve_selected_app(
            loaded=loaded, scaffold=scaffold, profile=selected_profile
        )
        results = _run_all_checks(
            only_provider=only_provider,
            environment=environment,
            selected=selected,
        )
        fix_results: list[FixResult] = []

        if fix:
            # ``--fix`` handles the narrow, safe remediations: creating the
            # journal directory (E207).  API-key and mic-permission fixes
            # stay manual — no CLI should be writing to ``~/.bashrc`` or
            # flipping macOS privacy prompts on the user's behalf.
            results, fix_results = _apply_requested_fixes(
                results,
                only_provider=only_provider,
                environment=environment,
                selected=selected,
            )

        failed_fixes = sum(result.status == "failed" for result in fix_results)
        failed = any(r.status == "fail" for r in results) or failed_fixes > 0
        if json_output:
            fields: dict[str, Any] = {"environment": environment}
            if selected is not None:
                fields["selection"] = selected.as_dict()
            fields["probes"] = probe_summary(results)
            fields["checks"] = [r.as_dict() for r in results]
            if fix:
                fields["fixes"] = [result.as_dict() for result in fix_results]
            emit_json(json_envelope("doctor", status="error" if failed else "ok", **fields))
        else:
            _render_report(
                results,
                profile=environment,
                failed_fixes=failed_fixes,
                selected=selected,
            )

    raise typer.Exit(1 if failed else 0)


__all__: list[str] = ["doctor"]
