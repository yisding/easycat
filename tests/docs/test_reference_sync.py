"""The handwritten reference pages must list exactly what the code exports."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import easycat
from easycat.cli import _app
from easycat.cli.debug.bundles import bundles_app
from easycat.cli.diagnose._codes import META_ENTRIES
from easycat.config import EasyConfig
from easycat.events import Event

REPO_ROOT = Path(__file__).resolve().parents[2]


def _section_bullets(path: str, heading: str) -> set[str]:
    text = (REPO_ROOT / path).read_text(encoding="utf-8")
    section = text.split(f"## {heading}", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^- `(\w+)`", section, flags=re.MULTILINE))


def test_events_reference_tracks_public_event_types() -> None:
    exported = {
        name
        for name in easycat.__all__
        if isinstance(value := getattr(easycat, name), type)
        and issubclass(value, Event)
        and value is not Event
    }

    assert _section_bullets("docs/reference/events.md", "Event Catalog") == exported


def test_easyconfig_reference_tracks_config_fields() -> None:
    documented = _section_bullets("docs/reference/easyconfig.md", "Construction Fields")

    assert documented == {field.name for field in dataclasses.fields(EasyConfig)}


def test_cli_reference_lists_every_command() -> None:
    _app._register_commands()
    commands = {command.name for command in _app.app.registered_commands}
    commands |= {group.name for group in _app.app.registered_groups}
    bundles_commands = {command.name for command in bundles_app.registered_commands}
    page = (REPO_ROOT / "docs" / "cli.md").read_text(encoding="utf-8")

    assert set(re.findall(r"^easycat ([a-z][a-z-]*)", page, re.MULTILINE)) == commands
    assert set(re.findall(r"^easycat bundles ([a-z][a-z-]*)", page, re.MULTILINE)) == (
        bundles_commands
    )


def test_explain_topics_link_to_existing_pages() -> None:
    linked = {
        path
        for entry in META_ENTRIES.values()
        for path in re.findall(r"\bdocs/[\w./-]+\.md\b", entry.body)
    }

    assert linked
    assert sorted(path for path in linked if not (REPO_ROOT / path).is_file()) == []
