"""The pytest stub printed by ``easycat journal promote`` must survive printing.

The stub is Python source meant to be copied or redirected into a test file,
and it embeds the bot's reply as ``expected='...'``. The command prints it with
``stdout_console.print(stub)``, so Rich treats it as console markup: it wraps
long lines, removes markup-like ``[tags]``, replaces ``:emoji:`` codes and
raises ``MarkupError`` on an unmatched ``[/tag]``.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from rich.errors import MarkupError
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli._output import stdout_console
from easycat.debug.bundle import FORMAT_VERSION
from easycat.debug.testing import load_bundle

_LONG_REPLY = " ".join(
    [
        "Your table for four is booked for seven thirty this evening.",
        "We will hold it for fifteen minutes, so please call us if you are running late.",
    ]
    * 4
)

# Reply text that the printed stub does not reproduce.
_MANGLED_REPLIES = [
    pytest.param(_LONG_REPLY, id="long-reply-is-wrapped"),
    pytest.param("[laughs] That is a good one.", id="bracketed-tag-is-removed"),
    pytest.param("All done :rocket: goodbye.", id="emoji-code-is-replaced"),
    pytest.param("Your total is 40 [/hour].", id="closing-tag-crashes"),
]

_printed_through_rich_markup = pytest.mark.xfail(
    strict=True,
    raises=(AssertionError, MarkupError, SyntaxError),
    reason="journal promote prints the stub as wrapped Rich markup",
)


def _write_bundle(path: Path, reply: str) -> None:
    """Write a bundle with one clean, replayable turn that answered *reply*."""
    records = [
        {"name": "turn_started"},
        {"name": "agent_final", "data": {"stage": "agent", "text": reply}},
        {"name": "turn_ended"},
    ]
    for sequence, record in enumerate(records, start=1):
        record.update(sequence=sequence, kind="event", turn_id="t1", session_id="s")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"format_version": FORMAT_VERSION}))
        archive.writestr("journal.ndjson", "\n".join(json.dumps(r) for r in records))


def _promote(cli: CliRunner, tmp_path: Path, reply: str, *flags: str) -> str:
    """Promote the turn that answered *reply* and return the command's stdout."""
    source = tmp_path / "call.zip"
    _write_bundle(source, reply)
    out = tmp_path / "t1.zip"
    result = cli.invoke(app, ["journal", "promote", str(source), "t1", "--out", str(out), *flags])
    if isinstance(result.exception, MarkupError):
        raise result.exception
    if result.exit_code != 0:
        # Not an AssertionError, so an unrelated failure is not taken for the xfail.
        pytest.fail(f"journal promote exited {result.exit_code}: {result.exception!r}")
    return result.stdout


def _run_stub(stub: str, bundle_dir: Path) -> None:
    """Run the generated test as pytest would, with a minimal ``easycat_bundle``."""
    namespace: dict[str, object] = {}
    exec(compile(stub, "<promoted stub>", "exec"), namespace)  # noqa: S102 - stub built by this test
    generated_test = namespace["test_t1"]
    assert callable(generated_test)
    generated_test(lambda name: load_bundle(bundle_dir / name))


@pytest.fixture(autouse=True)
def _standard_terminal_width(monkeypatch: pytest.MonkeyPatch) -> None:
    # The console reads COLUMNS once, at import, so setting the variable is not enough.
    monkeypatch.setattr(stdout_console, "_width", 80)


@_printed_through_rich_markup
@pytest.mark.parametrize("reply", _MANGLED_REPLIES)
def test_printed_stub_passes_against_the_promoted_bundle(
    cli: CliRunner, tmp_path: Path, reply: str
) -> None:
    _run_stub(_promote(cli, tmp_path, reply), tmp_path)


def test_printed_stub_passes_for_a_short_plain_reply(cli: CliRunner, tmp_path: Path) -> None:
    """Control: a reply that Rich leaves alone."""
    _run_stub(_promote(cli, tmp_path, "hello there"), tmp_path)


@pytest.mark.parametrize("reply", _MANGLED_REPLIES)
def test_json_stub_passes_against_the_promoted_bundle(
    cli: CliRunner, tmp_path: Path, reply: str
) -> None:
    """Control: ``--json`` bypasses Rich, so the same stub is intact there."""
    _run_stub(json.loads(_promote(cli, tmp_path, reply, "--json"))["stub"], tmp_path)
