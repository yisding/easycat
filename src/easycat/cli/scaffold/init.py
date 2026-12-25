"""``easycat init`` — write a new project from a template."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.prompt import Prompt

from easycat.cli._errors import cli_command
from easycat.cli._output import (
    emit_command_error,
    emit_json,
    info,
    json_envelope,
    stderr_console,
    stdout_console,
    success,
)
from easycat.cli.scaffold._render import (
    DEFAULT_AGENT_NAME,
    DEFAULT_INSTRUCTIONS,
    render_project,
    run_command,
)
from easycat.cli.scaffold._schema import InitConfig, parse_config
from easycat.cli.scaffold._source import EasyCatSource, choose_source, easycat_requirement
from easycat.cli.scaffold._templates import TEMPLATES, template_files
from easycat.errors import EASYCAT_E101, EASYCAT_E102, EASYCAT_E103, EasyConfigError

DEFAULT_TEMPLATE = "openai-agents"


@cli_command
def init(
    name: str | None = typer.Argument(None, metavar="NAME", help="The folder to create."),
    template: str | None = typer.Option(
        None,
        "--template",
        "-t",
        help=f"What to start from. The default is {DEFAULT_TEMPLATE}.",
    ),
    list_templates: bool = typer.Option(False, "--list-templates", help="Show every template."),
    config: str | None = typer.Option(
        None,
        "--config",
        "-c",
        help="All choices as JSON, for a program. See: easycat explain init-schema.",
    ),
    easycat_source: str | None = typer.Option(
        None,
        "--easycat-source",
        help="Folder with a checkout of EasyCat, for the project to use.",
    ),
    easycat_git: str | None = typer.Option(
        None, "--easycat-git", help="Git address of EasyCat, for the project to use."
    ),
    easycat_git_rev: str | None = typer.Option(
        None, "--easycat-git-rev", help="Branch, tag or commit of --easycat-git."
    ),
    force: bool = typer.Option(False, "--force", help="Write into a folder that has files."),
    no_git: bool = typer.Option(False, "--no-git", help="Do not run `git init`."),
    json_output: bool = typer.Option(False, "--json", help="Print JSON, for a program."),
) -> None:
    """Create a project with a bot, its tests and its settings.

    easycat init my-agent                           asks what to make

    easycat init my-agent --template text-chat      from this template

    easycat init --list-templates                   what there is to start from
    """
    if list_templates:
        _list_templates(json_output)
        return
    if name is None:
        emit_command_error(
            "init",
            "Missing argument 'NAME'. Usage: easycat init NAME. "
            "See the templates with: easycat init --list-templates",
            json_output=json_output,
        )
        raise typer.Exit(2)

    if config is not None:
        cfg = parse_config(config)
    elif stderr_console.is_terminal and not json_output:
        cfg = _ask(template)
    else:
        cfg = InitConfig(template=template or DEFAULT_TEMPLATE)
    _check_choices(cfg)
    source = choose_source(
        cfg.easycat_source if easycat_source is None else easycat_source,
        cfg.easycat_git if easycat_git is None else easycat_git,
        # The revision in the JSON belongs to the address in the JSON.
        cfg.easycat_git_rev
        if easycat_git is None and easycat_git_rev is None
        else easycat_git_rev,
    )
    target = _new_folder(name, force=force)
    files = render_project(cfg, target.name, source)
    for path, text in files.items():
        (target / path).parent.mkdir(parents=True, exist_ok=True)
        (target / path).write_text(text, encoding="utf-8")
    has_git = not no_git and _git_init(target)

    if json_output:
        emit_json(
            json_envelope(
                "init",
                path=str(target),
                template=cfg.template,
                files=list(files),
                easycat_source=str(source.local_path) if source.local_path else None,
                easycat_git=source.git_url,
                easycat_git_rev=source.git_rev,
                git=has_git,
                next_step_commands=_next_steps(str(target), cfg.template),
            )
        )
        return
    _report(name, cfg.template, files, source)
    if not no_git:
        success("git init") if has_git else info("git init skipped (git not available)")
    _print_next_steps(name, cfg.template)


def _list_templates(json_output: bool) -> None:
    if json_output:
        emit_json(
            json_envelope(
                "init",
                templates=[_catalog_entry(name) for name in TEMPLATES],
            )
        )
        return
    width = max(map(len, TEMPLATES))
    for name, template in TEMPLATES.items():
        stdout_console.print(
            f"[cyan]{name:<{width}}[/]  {escape(template.description)}", soft_wrap=True
        )
    stdout_console.print(
        "\nUse one with: easycat init my-agent --template NAME\n"
        "Every detail, for a program: easycat init --list-templates --json",
        soft_wrap=True,
    )


def _catalog_entry(name: str) -> dict[str, Any]:
    template = TEMPLATES[name]
    return {
        "name": name,
        "description": template.description,
        "where": template.where,
        "required_env": list(template.required_env),
        "requirement": easycat_requirement(template.extras),
        "takes_settings": template.takes_settings,
        "files": sorted(template_files(name)),
        "next_step_commands": [
            f"easycat init my-agent --template {name}",
            *_next_steps("my-agent", name),
        ],
    }


def _ask(template: str | None) -> InitConfig:
    """Ask for what the command line leaves open."""
    if template is None:
        template = Prompt.ask(
            "Template", choices=list(TEMPLATES), default=DEFAULT_TEMPLATE, console=stderr_console
        )
    agent_name = Prompt.ask("Agent name", default=DEFAULT_AGENT_NAME, console=stderr_console)
    instructions = Prompt.ask(
        "Agent instructions", default=DEFAULT_INSTRUCTIONS, console=stderr_console
    )
    return InitConfig(template, agent_name=agent_name, agent_instructions=instructions)


def _check_choices(cfg: InitConfig) -> None:
    """Refuse now what would stop the new bot from starting."""
    from easycat.app import VoiceApp

    if cfg.template not in TEMPLATES:
        raise EASYCAT_E103(template=cfg.template, available=", ".join(TEMPLATES))
    settings = {
        name: value for name in ("stt", "tts", "mcp_servers") if (value := getattr(cfg, name))
    }
    template = TEMPLATES[cfg.template]
    if settings and not template.takes_settings:
        raise EASYCAT_E102(
            problem=f"template {cfg.template!r} chooses its providers itself. "
            f"Leave out {', '.join(settings)}, or pick another template"
        )
    for problem in VoiceApp(agent=None, **settings).check(template.where).problems:
        if problem.kind == "settings" and problem.setting != "where":
            if isinstance(problem.error, EasyConfigError):
                raise EASYCAT_E102(problem=str(problem))
            raise problem.error


def _new_folder(name: str, *, force: bool) -> Path:
    """Create the folder. One that has files is only written into with ``--force``."""
    path = Path(name)
    # A link is refused even with --force, because it leads out of the place that was named.
    is_other = path.is_symlink() or (path.exists() and not path.is_dir())
    if is_other or (not force and path.is_dir() and any(path.iterdir())):
        raise EASYCAT_E101(target=str(path.absolute()))
    path.mkdir(parents=True, exist_ok=True)
    return path.resolve()


def _git_init(target: Path) -> bool:
    try:
        subprocess.run(
            ["git", "init", "--initial-branch=main"], cwd=target, check=True, capture_output=True
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False
    return True


def _next_steps(target: str, template: str) -> list[str]:
    return [
        f"cd {shlex.quote(target)}",
        "uv sync",
        "cp .env.example .env",
        "uv run easycat doctor",
        run_command(template),
    ]


def _report(name: str, template: str, files: dict[str, str], source: EasyCatSource) -> None:
    stderr_console.print(f"Creating [cyan]{escape(name)}/[/] from {template}")
    for path in files:
        success(path)
    if source.local_path is not None:
        info(f"It uses the EasyCat in {source.local_path}")
    elif source.git_url is not None:
        revision = f" at {source.git_rev}" if source.git_rev else ""
        info(f"It uses the EasyCat in {source.git_url}{revision}")


def _print_next_steps(name: str, template: str) -> None:
    stderr_console.print("\n[bold]Next steps:[/]")
    for command in _next_steps(name, template):
        note = "  [dim]# then put your keys in it[/]" if command.startswith("cp ") else ""
        stderr_console.print(f"  {escape(command)}{note}", soft_wrap=True)
