"""``easycat journal promote`` — promote one turn into a regression bundle."""

from __future__ import annotations

import keyword
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import typer

from easycat.cli._errors import cli_command
from easycat.cli._output import (
    emit_command_error,
    emit_json,
    json_envelope,
    stdout_console,
    success,
)
from easycat.cli.debug._common import _load_bundle_or_journal
from easycat.debug._turn_timeline import safe_turn_id
from easycat.debug.bundle import RunBundle
from easycat.debug.export import slice_bundle_by_turn
from easycat.redaction import contains_unredacted_sensitive_text, redact_text


def _promote_stub_test_name(turn_id: str) -> str:
    """Return a Python identifier-safe pytest name suffix for a turn id."""
    suffix = re.sub(r"[^0-9A-Za-z_]+", "_", turn_id).strip("_")
    if not suffix:
        suffix = "turn"
    if suffix[0].isdigit() or keyword.iskeyword(suffix):
        suffix = f"turn_{suffix}"
    return suffix


def _promote_test_stub(*, bundle_name: str, turn_id: str, expected: str | None) -> str:
    """Render a copy-pasteable pytest regression stub for a promoted turn.

    Uses the ``easycat_bundle`` fixture plus ``assert_no_error`` /
    ``assert_turn_completed`` / ``assert_exact_match`` from
    :mod:`easycat.debug.testing`.  When the turn's ``agent_final`` text was
    captured we assert it exactly; otherwise we emit a ``TODO`` so the
    author fills in the expected reply.
    """
    safe_id = _promote_stub_test_name(turn_id)
    if expected is not None:
        match_line = f"    assert_exact_match(bundle, expected={expected!r})"
    else:
        match_line = (
            "    # TODO: fill in the expected agent reply for this turn.\n"
            '    # assert_exact_match(bundle, expected="...")'
        )
    return "\n".join(
        [
            "from easycat.debug.testing import (",
            "    assert_exact_match,",
            "    assert_no_error,",
            "    assert_turn_completed,",
            ")",
            "",
            "",
            f"def test_{safe_id}(easycat_bundle):",
            f"    bundle = easycat_bundle({bundle_name!r})",
            "    assert_no_error(bundle)",
            f"    assert_turn_completed(bundle, {turn_id!r})",
            match_line,
            "",
        ]
    )


def _promoted_agent_text(records: list[dict[str, Any]]) -> str | None:
    """Return a safe ``agent_final`` expected value, or ``None`` if sensitive.

    ``journal promote`` prints a copy-pasteable pytest stub.  Journals can
    contain transcripts, tool payloads, and provider text, so never echo an
    ``agent_final`` value when the shared redaction policy would modify it or
    still considers it sensitive after redaction.  Returning ``None`` keeps the
    promoted bundle usable while making the stub ask the author to fill in the
    exact expectation locally.
    """
    for record in records:
        if record.get("name") != "agent_final":
            continue
        data = record.get("data")
        expected: str | None = None
        if isinstance(data, Mapping) and isinstance(data.get("text"), str):
            expected = data["text"]
        else:
            text = record.get("text")
            if isinstance(text, str):
                expected = text
        if expected is None:
            return None
        redacted = redact_text(expected)
        if redacted != expected or contains_unredacted_sensitive_text(redacted):
            return None
        return expected
    return None


def _write_and_check_slice(sliced: RunBundle, tmp_path: Path) -> tuple[int, str | None]:
    """Write *sliced* to *tmp_path* and prove the file loads.

    Returns ``(frame_count, None)``, or ``(0, message)`` when the bundle cannot
    be written or read back.  On any failure the temp file is removed so no
    half-written bundle lingers next to ``--out``.
    """
    try:
        sliced.save(tmp_path)
        return len(RunBundle.load(tmp_path).replay()), None
    except Exception as exc:  # noqa: BLE001 - never leave a temp behind
        tmp_path.unlink(missing_ok=True)
        return 0, f"Promoted turn does not load: {exc}"


def _publish_promoted_slice(tmp_path: Path, out: Path, *, force: bool) -> bool:
    """Publish a validated temp bundle, preserving a raced no-force output.

    Returns ``False`` only when a competing writer created *out* after the
    caller's initial destination check. Other I/O failures propagate after the
    temporary file is removed.
    """
    if force:
        try:
            tmp_path.replace(out)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        return True

    try:
        # Link gives the sibling temp's validated bytes a new name only when
        # the destination does not already exist. Unlike rename/replace, it
        # never turns a late competing output into an overwrite.
        os.link(tmp_path, out)
    except FileExistsError:
        tmp_path.unlink(missing_ok=True)
        return False
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    tmp_path.unlink()
    return True


@cli_command("journal_promote")
def promote_turn(
    bundle_path: Path = typer.Argument(
        ...,
        help=(
            "Path to a ZIP bundle archive (``.zip``, ``.bundle``, or "
            "``.easycat-bundle``) or a ``.sqlite`` journal."
        ),
    ),
    turn_id: str = typer.Argument(
        ...,
        help="Turn id to copy into a self-contained regression bundle.",
    ),
    out: Path = typer.Option(
        ...,
        "--out",
        "-o",
        help="Destination ``.zip`` for the single-turn regression bundle.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite the destination if it already exists.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable output."),
) -> None:
    """Copy one turn into a self-contained bundle and print a pytest stub for it.

    The bundle holds the turn's journal records and the audio they refer to. It
    is loaded back once before it is written to --out. The printed test uses the
    ``easycat_bundle`` fixture and checks what was recorded. It does not run your
    agent again, so it cannot catch a later change in the agent's behavior.
    """
    safe_id = safe_turn_id(turn_id)
    if safe_id is None:
        emit_command_error(
            "journal_promote",
            f"Invalid turn id: {turn_id!r}.",
            json_output=json_output,
            exit_code=2,
            path=str(bundle_path),
        )
        raise typer.Exit(2)

    if out.exists() and not force:
        emit_command_error(
            "journal_promote",
            f"Output already exists: {out}. Use --force to overwrite.",
            json_output=json_output,
            exit_code=101,
            path=str(bundle_path),
            out=str(out),
        )
        raise typer.Exit(101)

    if out.exists() and out.is_dir() and not out.is_symlink():
        # --force overwrites a destination *file*; refuse to recursively delete
        # a directory (e.g. the regressions dir passed in place of a .zip name).
        emit_command_error(
            "journal_promote",
            f"Output path is a directory: {out}. Pass a .zip file path, not a directory.",
            json_output=json_output,
            exit_code=2,
            path=str(bundle_path),
            out=str(out),
        )
        raise typer.Exit(2)

    bundle = _load_bundle_or_journal(
        bundle_path, command="journal_promote", json_output=json_output
    )
    turn_records = bundle.filter_by_turn(safe_id)
    if not turn_records:
        emit_command_error(
            "journal_promote",
            f"No journal records found for turn {safe_id!r}.",
            json_output=json_output,
            exit_code=5,
            path=str(bundle_path),
        )
        raise typer.Exit(5)

    try:
        sliced = slice_bundle_by_turn(bundle, safe_id)
    except ValueError:
        emit_command_error(
            "journal_promote",
            f"No journal records found for turn {safe_id!r}.",
            json_output=json_output,
            exit_code=5,
            path=str(bundle_path),
        )
        raise typer.Exit(5) from None

    # Write the slice to a temp .zip next to --out and load it back. Only a
    # bundle that loads is published; anything else deletes the temp and exits 6.
    import tempfile

    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=out.parent, suffix=".zip", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    frame_count, error_message = _write_and_check_slice(sliced, tmp_path)
    if error_message is not None:
        emit_command_error(
            "journal_promote",
            error_message,
            json_output=json_output,
            exit_code=6,
            path=str(bundle_path),
        )
        raise typer.Exit(6)

    if not _publish_promoted_slice(tmp_path, out, force=force):
        emit_command_error(
            "journal_promote",
            f"Output already exists: {out}. Use --force to overwrite.",
            json_output=json_output,
            exit_code=101,
            path=str(bundle_path),
            out=str(out),
        )
        raise typer.Exit(101)

    expected = _promoted_agent_text(turn_records)
    stub = _promote_test_stub(bundle_name=out.name, turn_id=safe_id, expected=expected)

    if json_output:
        emit_json(
            json_envelope(
                "journal_promote",
                path=str(bundle_path),
                turn_id=safe_id,
                out=str(out),
                records=len(turn_records),
                artifact_count=len(sliced.artifact_blobs),
                frames=frame_count,
                stub=stub,
            )
        )
        raise typer.Exit(0)

    success(f"Promoted turn {safe_id} to {out}")
    stdout_console.print(stub)
