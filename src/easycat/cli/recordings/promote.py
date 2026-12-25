"""``easycat promote`` turns one turn of a call into a bundle and a test."""

from __future__ import annotations

import keyword
import os
import re
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from easycat.bundles.bundle import RunBundle
from easycat.bundles.export import slice_bundle_by_turn
from easycat.bundles.turn_timeline import safe_turn_id
from easycat.cli._errors import CommandError
from easycat.cli._output import JsonOutput, emit_json, stdout_console, success
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.redaction import contains_unredacted_sensitive_text, redact_text
from easycat.testing.turns import find_record


def promote(
    path: RecordingPath,
    turn_id: Annotated[
        str,
        typer.Argument(
            metavar="TURN_ID",
            help="The turn to copy. 'easycat show' lists them.",
            show_default=False,
        ),
    ],
    out: Annotated[
        Path, typer.Option("--out", "-o", help="The .zip to write.", show_default=False)
    ],
    force: Annotated[bool, typer.Option("--force", help="Replace --out if it exists.")] = False,
    json_output: JsonOutput = False,
) -> None:
    """Save one turn as its own bundle, and print a test for it.

    The bundle has the records of the turn and its audio. The test checks what was recorded. It
    does not run your agent again, so it cannot notice that the agent changed.
    """
    turn = safe_turn_id(turn_id)
    if turn is None:
        raise CommandError(f"Invalid turn id: {turn_id!r}.", path=str(path))
    if out.is_dir() and not out.is_symlink():
        raise CommandError(
            f"{out} is a folder. Give --out the name of a .zip file.", path=str(path), out=str(out)
        )
    if out.exists() and not force:
        raise _already_exists(path, out)

    recording = open_recording(path)
    try:
        bundle = slice_bundle_by_turn(recording, turn)
    except ValueError as error:
        raise CommandError(
            f"This recording has no turn {turn!r}. 'easycat show' lists the turns.",
            exit_code=5,
            path=str(path),
        ) from error
    records = _save(bundle, out, path=path, force=force)
    test = _test_for(out.name, turn, _expected_answer(bundle))
    if json_output:
        emit_json(
            "promote",
            path=str(path),
            turn_id=turn,
            out=str(out),
            records=records,
            artifact_count=len(bundle.artifact_blobs),
            test=test,
        )
        return
    success(f"Saved turn {turn} to {out}")
    stdout_console.file.write(test)


def _already_exists(path: Path, out: Path) -> CommandError:
    return CommandError(
        f"{out} already exists. Use --force to replace it.",
        exit_code=101,
        path=str(path),
        out=str(out),
    )


def _save(bundle: RunBundle, out: Path, *, path: Path, force: bool) -> int:
    """Write ``bundle`` to ``out``, and return how many records it reads back.

    It is written next to ``out`` first, so ``out`` never holds a bundle that does not load.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out.parent, suffix=".zip", delete=False) as file:
        draft = Path(file.name)
    try:
        try:
            bundle.save(draft)
            records = len(list(RunBundle.load(draft).records()))
        except Exception as error:
            raise CommandError(
                f"The saved turn does not load: {error}", exit_code=6, path=str(path)
            ) from error
        if force:
            draft.replace(out)
        else:
            os.link(draft, out)  # Unlike replace, it refuses a file that appeared meanwhile.
    except FileExistsError:
        raise _already_exists(path, out) from None
    finally:
        draft.unlink(missing_ok=True)
    return records


def _expected_answer(turn: RunBundle) -> str | None:
    """Return what the agent answered, or ``None`` if a test file should not contain it."""
    record = find_record(turn, name="agent_final") or {}
    answer = (record.get("data") or {}).get("text")
    if not answer or redact_text(answer) != answer or contains_unredacted_sensitive_text(answer):
        return None
    return answer


def _test_for(bundle_name: str, turn_id: str, expected: str | None) -> str:
    """Write the test. Without ``expected``, its author has to fill in the answer."""
    check = (
        f"    assert_exact_match(bundle, expected={expected!r})\n"
        if expected is not None
        else "    # TODO: write the answer that you expect.\n"
        '    # assert_exact_match(bundle, expected="...")\n'
    )
    return (
        "from easycat.testing import assert_exact_match, assert_no_error, assert_turn_completed\n"
        "\n\n"
        f"def test_{_identifier(turn_id)}(easycat_bundle):\n"
        f"    bundle = easycat_bundle({bundle_name!r})\n"
        "    assert_no_error(bundle)\n"
        f"    assert_turn_completed(bundle, {turn_id!r})\n"
        f"{check}"
    )


def _identifier(turn_id: str) -> str:
    """Make the end of a Python function name from a turn id."""
    name = re.sub(r"[^0-9A-Za-z_]+", "_", turn_id).strip("_") or "turn"
    return f"turn_{name}" if name[0].isdigit() or keyword.iskeyword(name) else name
