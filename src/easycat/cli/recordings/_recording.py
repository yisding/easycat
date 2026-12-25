"""Opening a recording: a bundle that somebody saved, or the journal of a call."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from easycat.bundles.bundle import (
    BundleError,
    BundleInUseError,
    BundleVersionError,
    RunBundle,
)
from easycat.cli._errors import CommandError
from easycat.journal.crash_sweep import crash_dump_artifact_root

#: The PATH argument of every command that reads one recording.
RecordingPath = Annotated[
    Path,
    typer.Argument(
        metavar="PATH",
        help="A .zip bundle or a .sqlite journal. 'easycat list' finds them.",
        show_default=False,
    ),
]


def open_recording(path: Path) -> RunBundle:
    """Read the recording at ``path``, or stop the command with the reason."""
    if not path.exists():
        raise CommandError(
            f"No such recording: {path}. Run 'easycat list' to see what there is.",
            exit_code=5,
            path=str(path),
        )
    try:
        if path.suffix == ".sqlite":
            return RunBundle.from_partial_journal(path, artifact_root=artifact_root(path))
        return RunBundle.load(path)
    except (BundleVersionError, BundleInUseError) as error:
        message = str(error)
    except BundleError as error:
        message = f"Recording corrupt or unreadable: {error}"
    raise CommandError(message, exit_code=5, path=str(path))


def artifact_root(journal: Path) -> Path | None:
    """Return the folder with the audio of a ``.sqlite`` journal.

    A crash dump owns a sibling ``<id>.artifacts/`` snapshot, and nothing else may stand in
    for it: a later session that reused the id owns the shared ``artifacts/<id>/`` folder
    now. Every other journal uses that shared folder.
    """
    owned = crash_dump_artifact_root(journal)
    if owned.is_dir():
        return owned if any(owned.rglob("*.bin")) else None
    if journal.parent.name == "crash-dumps":
        return None
    shared = journal.parent.parent / "artifacts" / journal.stem
    return shared if shared.is_dir() else None
