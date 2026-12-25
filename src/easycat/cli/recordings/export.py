"""``easycat export`` copies a recording without the words, to give to somebody else."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape

from easycat.bundles.bundle import RunBundle
from easycat.cli._errors import CommandError
from easycat.cli._output import JsonOutput, emit_json, stdout_console, success, warn
from easycat.cli.recordings._context_projection import project_context_records
from easycat.cli.recordings._recording import RecordingPath, open_recording
from easycat.cli.recordings._records import detail_of, stage_of
from easycat.cli.recordings._summary import summarise
from easycat.redaction import (
    REDACTION_VERSION,
    contains_unredacted_sensitive_text,
    redact_text,
    redact_value,
)


def export(
    path: RecordingPath,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output", "-o", help="Folder to write. By default it is next to PATH: NAME-pack."
        ),
    ] = None,
    include_audio: Annotated[
        bool,
        typer.Option("--include-audio", help="Copy the audio too. People can be heard in it."),
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="Replace the output folder if it exists.")
    ] = False,
    json_output: JsonOutput = False,
) -> None:
    """Make a copy of a call that you can share, without its words.

    The copy is a folder with a README, a summary and a timeline of what happened when, for a
    colleague, a bug report or a coding agent. Words, prompts, tool data, error messages and
    secrets stay behind.
    """
    recording = open_recording(path)
    destination = output or path.with_name(f"{path.stem}-pack")
    _make_folder(destination, force=force)
    pack = _write_pack(recording, path, destination, include_audio=include_audio)
    if json_output:
        emit_json("export", output_path=str(destination), **pack)
        return
    if include_audio:
        warn("The pack contains audio. Treat it like the recording itself.")
    success(f"Wrote {destination}")
    stdout_console.print(escape(str(destination)), soft_wrap=True)


def _make_folder(folder: Path, *, force: bool) -> None:
    """Make an empty ``folder``. ``force`` deletes what is there, but never a folder you are in."""
    resolved = folder.resolve(strict=False)
    here, home = Path.cwd().resolve(), Path.home().resolve()
    if resolved in {Path(resolved.anchor), here, home, *here.parents, *home.parents}:
        raise CommandError(
            f"Refusing to export into {folder}.", exit_code=1, output_path=str(folder)
        )
    if os.path.lexists(folder):
        if not force:
            raise CommandError(
                f"{folder} already exists. Use --force to replace it.",
                exit_code=101,
                output_path=str(folder),
            )
        if folder.is_symlink() or not folder.is_dir():
            folder.unlink()
        else:
            shutil.rmtree(folder)
    folder.mkdir(parents=True)


def _write_pack(
    recording: RunBundle, path: Path, folder: Path, *, include_audio: bool
) -> dict[str, Any]:
    """Write the files, and return what ``summary.json`` says."""
    records = project_context_records(recording.records())
    manifest = recording.manifest
    pack: dict[str, Any] = {
        "source_path": redact_text(str(path)),
        "format_version": recording.format_version,
        "redaction": {"version": REDACTION_VERSION, "boundary": "context-pack-minimal"},
        "summary": redact_value(summarise(recording)),
        "manifest": {
            "provider_versions": redact_value(manifest.provider_versions),
            "config_snapshot": redact_value(manifest.config_snapshot),
            "env_metadata": redact_value(manifest.env_metadata),
            "journal_dropped_records": manifest.journal_dropped_records,
            "sharing_banner": redact_text(manifest.sharing_banner or recording.sharing_banner),
        },
        "artifacts": _copy_artifacts(recording, folder, include_audio=include_audio),
        "files": ["README.md", "summary.json", "timeline.md", "timeline.jsonl"],
    }
    if (folder / "artifacts").exists():
        pack["files"].append("artifacts/")
    texts = {
        "README.md": _readme(pack),
        "summary.json": json.dumps({"schema_version": 1, **pack}, indent=2) + "\n",
        "timeline.md": _timeline_markdown(records),
        "timeline.jsonl": "".join(json.dumps(record) + "\n" for record in records),
    }
    for name, text in texts.items():
        if contains_unredacted_sensitive_text(text):
            raise CommandError(
                f"Export stopped: {name} would contain a secret.", exit_code=1, path=str(path)
            )
    for name, text in texts.items():
        (folder / name).write_text(text, encoding="utf-8")
    return pack


def _copy_artifacts(
    recording: RunBundle, folder: Path, *, include_audio: bool
) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    for ref, entry in sorted(recording.artifact_index.items()):
        artifact = {
            "ref": redact_value(ref, "artifact_ref"),
            "size_bytes": entry.size_bytes,
            "included": False,
        }
        data = recording.artifact_blobs.get(ref) if include_audio else None
        if data is not None:
            name = f"artifacts/{ref}.bin"
            (folder / "artifacts").mkdir(exist_ok=True)
            (folder / name).write_bytes(data)
            artifact |= {"included": True, "path": name}
        artifacts.append(artifact)
    return artifacts


def _readme(pack: Mapping[str, Any]) -> str:
    summary = pack["summary"]
    return f"""\
# One recorded EasyCat call, without the words

Source: {pack["source_path"]}
Session: {summary["session_id"] or "(unknown)"}
Records: {summary["records"]}
Errors: {summary["errors"]}

- summary.json: counts, turns, likely issues, provider versions and the list of audio files.
- timeline.md: what happened when, to read.
- timeline.jsonl: the same, one record on each line, for a script or a coding agent.

What was said, prompts, tool data, error messages, tracebacks and secrets are left out. The
recording itself still has them, so do not share that one.

Error codes and fields are explained by `easycat explain CODE` and `easycat explain json-schema`.
"""


def _markdown_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return redact_text(text).replace("\n", " ").replace("|", r"\|")


def _timeline_markdown(records: list[dict[str, Any]]) -> str:
    lines = [
        "# Timeline",
        "",
        "| seq | kind | name | turn | stage | detail |",
        "|---:|---|---|---|---|---|",
    ]
    for record in records:
        lines.append(
            "| "
            + " | ".join(
                (
                    _markdown_cell(record.get("sequence")),
                    _markdown_cell(record.get("kind")),
                    _markdown_cell(record.get("name")),
                    _markdown_cell(record.get("turn_id")),
                    _markdown_cell(stage_of(record)),
                    _markdown_cell(detail_of(record)),
                )
            )
            + " |"
        )
    lines.append("")
    return "\n".join(lines)
