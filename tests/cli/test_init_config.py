"""The JSON of ``easycat init --config``."""

from __future__ import annotations

import json
from typing import Any

import pytest

from easycat.cli.scaffold._schema import CONFIG_KEYS, InitConfig, parse_config
from easycat.errors import EasyCatError

_CHOICES: dict[str, Any] = {
    "agent_name": "Support",
    "agent_instructions": "Help the caller.",
    "stt": "deepgram/flux",
    "tts": "elevenlabs",
    "mcp_servers": ["stdio:///bin/echo"],
    "easycat_source": "../easycat",
    "easycat_git": "https://example.com/easycat.git",
    "easycat_git_rev": "main",
}


def _raw(**values: Any) -> str:
    return json.dumps({"schema_version": 1, "template": "text-chat", **values})


def test_every_key_is_read() -> None:
    assert {"schema_version", "template", *_CHOICES} == set(CONFIG_KEYS)
    assert parse_config(_raw(**_CHOICES)) == InitConfig("text-chat", **_CHOICES)


def test_null_means_that_the_template_chooses() -> None:
    assert parse_config(_raw(**dict.fromkeys(_CHOICES))) == InitConfig("text-chat")


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("{", "not valid JSON"),
        ('{"schema_version": ' + "9" * 5000 + "}", "not valid JSON"),
        ("[" * 100_000, "not valid JSON"),
        ("[]", "top-level value must be a JSON object"),
        ('{"template": "text-chat"}', "missing required key 'schema_version'"),
        (_raw(schema_version=True), "unsupported schema_version=True"),
        (_raw(schema_version=1.0), "unsupported schema_version=1.0"),
        (_raw(schema_version="1"), "unsupported schema_version='1'"),
        (_raw(schema_version=2), "unsupported schema_version=2"),
        ('{"schema_version": 1}', "missing required key 'template'"),
        (_raw(template=42), "'template' must be a string"),
        (_raw(template=" \t"), "'template' must be a non-empty string"),
        (_raw(extra=True), "unknown key 'extra'"),
        (_raw(agent_nme="Bob"), "Did you mean 'agent_name'?"),
        (_raw(stt=42), "'stt' must be a string"),
        (_raw(easycat_git=["x"]), "'easycat_git' must be a string"),
        (_raw(mcp_servers="stdio:///x"), "'mcp_servers' must be a list of strings"),
        (_raw(mcp_servers=["stdio:///x", 1]), "'mcp_servers' must be a list of strings"),
    ],
)
def test_a_mistake_is_named(raw: str, problem: str) -> None:
    with pytest.raises(EasyCatError) as caught:
        parse_config(raw)

    assert caught.value.code == "EASYCAT_E102"
    assert problem in caught.value.message
