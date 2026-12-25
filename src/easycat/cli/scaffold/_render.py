"""Write a project from its template and the user's choices.

A template is a small project of ordinary files. ``$NAME`` in a file is replaced by one of
the values that :func:`render_project` collects, and the providers that the user chose go into
the ``VoiceApp(...)`` call of ``agent.py``.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
from string import Template
from typing import Any

from easycat._provider_registry import provider_env_vars, provider_extras
from easycat.cli.scaffold._schema import InitConfig
from easycat.cli.scaffold._source import EasyCatSource, easycat_requirement
from easycat.cli.scaffold._templates import TEMPLATES, template_files

DEFAULT_AGENT_NAME = "Support"
DEFAULT_INSTRUCTIONS = "You are a helpful assistant. You speak, so keep your answers short."

_APP_CALL = re.compile(r"VoiceApp\((\w+)\)")


def render_project(cfg: InitConfig, project: str, source: EasyCatSource) -> dict[str, str]:
    """Return the text of each file of the project, by its path in it."""
    template = TEMPLATES[cfg.template]
    chosen = [_provider_name(choice) for choice in (cfg.stt, cfg.tts) if choice]
    known_extras = provider_extras()
    extras = [*template.extras, *(known_extras[name] for name in chosen if name in known_extras)]
    known_keys = provider_env_vars()
    keys = {known_keys[name] for name in chosen if name in known_keys}
    values = {
        "AGENT_NAME": _in_quotes(cfg.agent_name or DEFAULT_AGENT_NAME),
        "AGENT_INSTRUCTIONS": _in_quotes(cfg.agent_instructions or DEFAULT_INSTRUCTIONS),
        "PROJECT_NAME": project,
        "PYPROJECT_NAME": _distribution_name(project),
        "REQUIREMENT": easycat_requirement(tuple(dict.fromkeys(extras))),
        "RUN_COMMAND": run_command(cfg.template),
        "WHERE": template.where,
        "REQUIRED_ENV": json.dumps(template.required_env),
        "PROVIDER_KEYS": "\n".join(f"{key}=" for key in sorted(keys - {*template.required_env})),
        "EASYCAT_SOURCE": source.as_toml(),
    }
    files = {
        name: _fill_in(path.read_text(encoding="utf-8"), values)
        for name, path in template_files(cfg.template).items()
    }
    if template.takes_settings:
        files["agent.py"] = _with_settings(files["agent.py"], cfg)
    return files


def run_command(template: str) -> str:
    """Return the command that starts the bot, from the folder of the project."""
    return f"uv run easycat serve agent.py {TEMPLATES[template].where}"


def _provider_name(choice: str) -> str:
    """Return ``deepgram`` for ``"deepgram/flux"``."""
    return choice.partition("/")[0].strip().lower()


def _distribution_name(project: str) -> str:
    """Return a name that packaging tools accept, close to the name of the folder."""
    name = _normalized(project) or "easycat-agent"
    dependencies = [
        re.split(r"[^\w.-]", item)[0] for item in importlib.metadata.requires("easycat") or ()
    ]
    # uv cannot install a package into a project of the same name.
    is_taken = name in {"easycat", *map(_normalized, dependencies)}
    return f"{name}-bot" if is_taken else name


def _normalized(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()


def _fill_in(text: str, values: dict[str, str]) -> str:
    for name, value in values.items():
        if not value:  # Its line goes too.
            text = text.replace(f"${name}\n", "")
    return Template(text).safe_substitute(values)


def _with_settings(agent_py: str, cfg: InitConfig) -> str:
    """Add the settings that the user chose to ``app = VoiceApp(agent)``."""
    settings: dict[str, Any] = {
        name: value for name in ("stt", "tts", "mcp_servers") if (value := getattr(cfg, name))
    }
    if not settings:
        return agent_py
    lines = "".join(f"    {name}={_literal(value)},\n" for name, value in settings.items())
    return _APP_CALL.sub(lambda call: f"VoiceApp(\n    {call[1]},\n{lines})", agent_py, count=1)


def _literal(value: str | list[str]) -> str:
    """Write a value as Python that is also valid UTF-8.

    JSON writes text and lists as Python does. It lets half of a surrogate pair through,
    which no file can hold, so that is escaped.
    """
    text = json.dumps(value, ensure_ascii=False)
    return re.sub("[\ud800-\udfff]", lambda half: f"\\u{ord(half[0]):04x}", text)


def _in_quotes(value: str) -> str:
    """Return what goes between the quotes that the template already has."""
    return _literal(value)[1:-1]
