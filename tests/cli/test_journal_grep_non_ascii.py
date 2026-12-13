"""``easycat journal grep`` must find non-ASCII transcript text.

The command reuses ``easycat.debugger._records._search_records``, whose
haystack is ``json.dumps(data)`` with ASCII escaping, so ``José`` in a
transcript is stored in the haystack as ``Jos\\u00e9`` and never matches.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.debug.bundle import FORMAT_VERSION


def _write_bundle(path: Path, records: list[dict]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "manifest.json",
            json.dumps({"format_version": FORMAT_VERSION, "provider_versions": {}}),
        )
        zf.writestr("journal.ndjson", "\n".join(json.dumps(r) for r in records))


def _bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "grep.zip"
    _write_bundle(
        bundle,
        [
            {
                "sequence": 1,
                "name": "stt_final",
                "turn_id": "t1",
                "data": {"text": "Hola, me llamo José"},
            },
            {"sequence": 2, "name": "tts_frame", "turn_id": "t2", "data": {"codec": "pcm"}},
        ],
    )
    return bundle


@pytest.mark.xfail(
    strict=True,
    reason="journal grep searches json.dumps(data) with ensure_ascii=True",
)
def test_journal_grep_finds_non_ascii_transcript_text(cli: CliRunner, tmp_path: Path) -> None:
    result = cli.invoke(
        app, ["journal", "grep", str(_bundle(tmp_path)), "--query", "José", "--json"]
    )
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["total"] == 1
    assert [m["sequence"] for m in payload["matches"]] == [1]


def test_journal_grep_finds_ascii_part_of_same_transcript(cli: CliRunner, tmp_path: Path) -> None:
    result = cli.invoke(
        app, ["journal", "grep", str(_bundle(tmp_path)), "--query", "llamo", "--json"]
    )
    assert result.exit_code == 0, result.stderr
    payload = json.loads(result.stdout)
    assert [m["sequence"] for m in payload["matches"]] == [1]
