"""Read the JSON that ``easycat init --config`` takes.

``easycat explain init-schema`` documents it. A key that is not known is an error with a
suggestion, so that a coding agent finds its typo at once.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from difflib import get_close_matches
from typing import Any, NoReturn

from easycat.errors import EASYCAT_E102

SCHEMA_VERSION = 1


@dataclass
class InitConfig:
    """What a new project is made of. ``None`` leaves a choice to the template."""

    template: str
    agent_name: str | None = None
    agent_instructions: str | None = None
    stt: str | None = None
    tts: str | None = None
    mcp_servers: list[str] = field(default_factory=list)
    easycat_source: str | None = None
    easycat_git: str | None = None
    easycat_git_rev: str | None = None


CONFIG_KEYS: tuple[str, ...] = ("schema_version", *(item.name for item in fields(InitConfig)))


def parse_config(raw: str) -> InitConfig:
    """Return the settings in ``raw``. Raises ``EASYCAT_E102`` if there is anything wrong."""
    payload = _json_object(raw)
    if "schema_version" not in payload:
        _reject("missing required key 'schema_version'")
    version = payload.pop("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        _reject(
            f"unsupported schema_version={version!r}. "
            f"This version of easycat understands schema_version={SCHEMA_VERSION}"
        )
    for key, value in payload.items():
        _check_value(key, value)
    if "template" not in payload:
        _reject("missing required key 'template'")
    if not isinstance(payload["template"], str):
        _reject("'template' must be a string")
    if not payload["template"].strip():
        _reject("'template' must be a non-empty string")
    return InitConfig(**{key: value for key, value in payload.items() if value is not None})


def _json_object(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        _reject(f"not valid JSON ({exc.msg} at column {exc.colno})")
    except RecursionError:
        _reject("not valid JSON (maximum nesting depth exceeded)")
    except ValueError as exc:  # An integer with more digits than Python converts.
        _reject(f"not valid JSON ({exc})")
    if not isinstance(payload, dict):
        _reject("top-level value must be a JSON object")
    return payload


def _check_value(key: str, value: Any) -> None:
    if key not in CONFIG_KEYS:
        close = get_close_matches(key, CONFIG_KEYS, n=1, cutoff=0.5)
        _reject(f"unknown key {key!r}." + (f" Did you mean {close[0]!r}?" if close else ""))
    if value is None:
        return
    if key == "mcp_servers":
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            _reject(f"{key!r} must be a list of strings")
    elif not isinstance(value, str):
        _reject(f"{key!r} must be a string")


def _reject(problem: str) -> NoReturn:
    raise EASYCAT_E102(problem=problem)
