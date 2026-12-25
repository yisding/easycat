"""Move the journals of crashed sessions to ``crash-dumps/``, where ``easycat list`` finds them.

Each journal that opens runs :func:`sweep_crashed_journals` once. A session with the same id finds
its own old journal in ``SqliteJournal._reconcile_prior_session``.

A journal has crashed when it was not closed cleanly and nobody uses it. Two things show that
somebody does:

1. ``live_pid`` in its ``session_state`` names a process that runs, and ``live_pid_start`` says
   that it is the same process, not a later one with the same number. Between two turns, this is
   the only sign.
2. Somebody holds the write lock.

The first is read from a read-only connection. Opening for writing changes a journal, so only one
that already looks crashed is opened that way. When something cannot be read, the journal counts
as in use, because a mistake would delete a call.
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Final

from easycat._internal.private_files import (
    SQLITE_SIDECAR_SUFFIXES,
    copy_private_file,
    mkdir_private,
    sqlite_readonly_uri,
)
from easycat.journal._lock import journal_file_claim
from easycat.journal.artifacts import is_artifact_ref, remove_session_artifacts

logger = logging.getLogger(__name__)


def _boot_id() -> str | None:
    """Return what tells one boot of this machine from another, on Linux."""
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return boot_id if boot_id and ":" not in boot_id else None


def _process_start_token(pid: int) -> str | None:
    """Return when *pid* started, in clock ticks since boot. Linux only."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (OSError, UnicodeError):
        return None
    # The name in field 2 can contain spaces and parentheses, so start after its last ")". The
    # first field there is number 3, and the start time is number 22.
    closing_paren = stat.rfind(")")
    if closing_paren < 0:
        return None
    fields = stat[closing_paren + 1 :].split()
    if len(fields) <= 19:
        return None
    token = fields[19]
    return token if token.isdecimal() else None


# So that ``ps`` can never keep a session from starting.
_PS_TIMEOUT_S: Final = 2.0


def _process_start_wallclock(pid: int) -> str | None:
    """Return when *pid* started, as ``ps`` prints it, for macOS and the BSDs.

    It is exact to a second, which is enough to notice a number that is used again.
    """
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=_PS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    # Collapse whitespace: ``lstart`` pads single-digit days ("Sep  5").
    value = " ".join(result.stdout.split())
    return value or None


def _process_birth_identity(pid: int) -> str | None:
    """Return what tells process *pid* from a later one with the same number, or None.

    The clock ticks of Linux start again at each boot, so the id of the boot is part of it. The
    time from ``ps`` has its own prefix, so that the two are never equal.
    """
    start_token = _process_start_token(pid)
    if start_token is not None:
        boot_id = _boot_id()
        if boot_id is None:
            return None
        return f"{boot_id}:{start_token}"
    wallclock = _process_start_wallclock(pid)
    if wallclock is None:
        return None
    return f"lstart:{wallclock}"


_SELF_BIRTH_IDENTITY: tuple[int, str | None] | None = None


def self_birth_identity() -> str | None:
    """The same for this process, computed once, because ``ps`` is slow.

    A forked child has another pid and computes its own.
    """
    global _SELF_BIRTH_IDENTITY
    pid = os.getpid()
    cached = _SELF_BIRTH_IDENTITY
    if cached is not None and cached[0] == pid:
        return cached[1]
    identity = _process_birth_identity(pid)
    _SELF_BIRTH_IDENTITY = (pid, identity)
    return identity


def _pid_alive(pid: int) -> bool:
    """Whether a process with this number runs. When we may not know, the answer is yes."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _copy_journal_to_crash_dump(db_path: Path, crash_path: Path) -> None:
    """Copy a journal that nobody has open to *crash_path*.

    The last records may be only in the WAL file, so they are moved into the main file first.
    """
    if db_path.is_symlink():
        raise OSError(f"Refusing symlinked journal path: {db_path}")
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
    except sqlite3.OperationalError:
        pass

    copy_private_file(db_path, crash_path)
    # When somebody still reads the journal, the WAL file is not empty.
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        sidecar = Path(str(db_path) + suffix)
        crash_sidecar = Path(str(crash_path) + suffix)
        try:
            copy_private_file(sidecar, crash_sidecar)
        except FileNotFoundError:
            pass


def crash_dump_artifact_root(crash_path: Path) -> Path:
    """Return the folder with the artifacts of a crash dump."""
    return crash_path.with_name(f"{crash_path.stem}.artifacts")


def reserve_crash_dump_paths(root: Path, session_id: str) -> tuple[Path, Path]:
    """Return a new path for a crash dump, and the folder for its artifacts.

    A second crash of the same session gets a number at the end of its name. The folder is created
    here, so that another process cannot choose the same name.
    """
    crash_dir = root / "crash-dumps"
    mkdir_private(crash_dir)
    suffix = 0
    while True:
        suffix_text = "" if suffix == 0 else f"-{suffix}"
        crash_path = crash_dir / f"{session_id}{suffix_text}.sqlite"
        artifact_root = crash_dump_artifact_root(crash_path)
        if crash_path.exists():
            suffix += 1
            continue
        try:
            artifact_root.mkdir(mode=0o700)
        except FileExistsError:
            suffix += 1
            continue
        os.chmod(artifact_root, 0o700)
        return crash_path, artifact_root


def snapshot_crash_dump_artifacts(
    root: Path,
    db_path: Path,
    artifact_root: Path,
) -> bool:
    """Copy the artifacts that *db_path* refers to into *artifact_root*.

    Returns False and copies nothing when one is missing. The caller then keeps the original.
    """
    try:
        unsafe_target = artifact_root.is_symlink() or not artifact_root.is_dir()
    except OSError as exc:
        raise OSError(f"Crash artifact reservation is unavailable: {artifact_root}") from exc
    if unsafe_target:
        raise OSError(f"Crash artifact reservation is unsafe: {artifact_root}")

    refs = _referenced_artifact_refs(db_path)
    if refs is None:
        return False
    if not refs:
        return True

    artifacts_dir = root / "artifacts"
    source_root = artifacts_dir / db_path.stem
    try:
        unsafe_source = (
            artifacts_dir.is_symlink() or source_root.is_symlink() or not source_root.is_dir()
        )
    except OSError:
        unsafe_source = True
    if unsafe_source:
        return False

    sources: list[tuple[str, Path]] = []
    for ref in refs:
        source = _artifact_source_path(source_root, ref)
        if source is None:
            logger.warning(
                "Crash journal %s references unavailable artifacts; "
                "keeping it without an artifact snapshot",
                db_path,
            )
            return False
        sources.append((ref, source))

    for ref, source in sources:
        target_dir = artifact_root / ref[:2]
        mkdir_private(target_dir)
        target = target_dir / f"{ref}.bin"
        copy_private_file(source, target)
    return True


def discard_crash_dump(crash_path: Path, artifact_root: Path) -> None:
    """Remove a dump that is not complete."""
    for suffix in ("", *SQLITE_SIDECAR_SUFFIXES):
        try:
            Path(str(crash_path) + suffix).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.debug("Failed to remove incomplete crash dump %s", crash_path, exc_info=True)
    try:
        if artifact_root.is_symlink() or not artifact_root.is_dir():
            artifact_root.unlink(missing_ok=True)
        else:
            shutil.rmtree(str(artifact_root))
    except OSError:
        # If the folder has become a link in the meantime, remove the link and not its target.
        try:
            if artifact_root.is_symlink():
                artifact_root.unlink()
                return
        except OSError:
            pass
        logger.debug(
            "Failed to remove incomplete crash artifact reservation %s",
            artifact_root,
            exc_info=True,
        )


def _referenced_artifact_refs(db_path: Path) -> set[str] | None:
    """Return the refs of all artifacts in a journal, or None when it cannot be read."""
    try:
        conn = sqlite3.connect(sqlite_readonly_uri(db_path), uri=True)
    except sqlite3.DatabaseError:
        return None
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(journal)")}
        if not {"input_ref", "output_ref"} & columns:
            return set()
        select_columns = [column for column in ("input_ref", "output_ref") if column in columns]
        refs: set[str] = set()
        query = f"SELECT {', '.join(select_columns)} FROM journal"
        for row in conn.execute(query):
            for ref in row:
                if is_artifact_ref(ref):
                    refs.add(ref)
        return refs
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()


def _artifact_source_path(source_root: Path, ref: str) -> Path | None:
    """Find one artifact, refusing a symlink."""
    path = source_root / ref[:2] / f"{ref}.bin"
    try:
        valid_source = not path.parent.is_symlink() and path.is_file() and not path.is_symlink()
    except OSError:
        return None
    return path if valid_source else None


def _crashed_state(db_path: Path) -> str:
    """Return ``"crashed"``, ``"clean"``, ``"empty"``, or ``"skip"`` when it is not ours."""
    try:
        if db_path.is_symlink():
            return "skip"
    except OSError:
        return "skip"
    read_state = _read_only_state(db_path)
    if read_state != "crashed":
        return read_state
    try:
        conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=0)
    except sqlite3.OperationalError:
        return "skip"
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return "skip"
        conn.execute("ROLLBACK")
        return "crashed"
    except sqlite3.OperationalError:
        return "skip"
    finally:
        conn.close()


def _read_only_state(db_path: Path) -> str:
    """Do the part of :func:`_crashed_state` that needs no write access."""
    try:
        conn = sqlite3.connect(sqlite_readonly_uri(db_path), uri=True)
    except sqlite3.DatabaseError:
        return "skip"
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "journal" not in tables or "session_state" not in tables:
            return "skip"
        if _has_live_pid(conn):
            return "skip"
        clean = conn.execute(
            "SELECT value FROM session_state WHERE key = 'clean_close'"
        ).fetchone()
        if clean is not None and clean[0] not in (None, "", "0"):
            return "clean"
        count_row = conn.execute("SELECT COUNT(*) FROM journal").fetchone()
        if not count_row or count_row[0] == 0:
            return "empty"
        return "crashed"
    except sqlite3.DatabaseError:
        return "skip"
    finally:
        conn.close()


def _has_live_pid(conn: sqlite3.Connection) -> bool:
    """Whether the process that opened the journal still runs."""
    row = conn.execute("SELECT value FROM session_state WHERE key = 'live_pid'").fetchone()
    if row is None or row[0] in (None, ""):
        return False
    try:
        pid = int(row[0])
    except (TypeError, ValueError):
        return False
    if not _pid_alive(pid):
        return False

    birth_row = conn.execute(
        "SELECT value FROM session_state WHERE key = 'live_pid_start'"
    ).fetchone()
    if birth_row is None or birth_row[0] in (None, ""):
        return True
    current_birth = _process_birth_identity(pid)
    if current_birth is None:
        return True
    return str(birth_row[0]) == current_birth


def is_journal_live(db_path: Path) -> bool:
    """Whether a session uses this journal, or may use it. Retention must leave it alone then."""
    try:
        if db_path.is_symlink():
            return True
    except OSError:
        return True
    try:
        conn = sqlite3.connect(sqlite_readonly_uri(db_path), uri=True)
    except sqlite3.DatabaseError:
        return True
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "session_state" not in tables:
            return False  # Not one of our journals.
        if _has_live_pid(conn):
            return True
        clean = conn.execute(
            "SELECT value FROM session_state WHERE key = 'clean_close'"
        ).fetchone()
        if clean is not None and clean[0] not in (None, "", "0"):
            return False
    except sqlite3.DatabaseError:
        return True
    finally:
        conn.close()

    # As in ``_crashed_state``, a held lock is the last sign.
    try:
        probe = sqlite3.connect(str(db_path), isolation_level=None, timeout=0)
    except sqlite3.OperationalError:
        return True
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        probe.close()


def sweep_crashed_journals(data_dir: str | Path, *, skip: Path | None = None) -> int:
    """Move every crashed journal below *data_dir* to ``crash-dumps/``, and return how many.

    *skip* is the journal that the caller is opening. A failure is logged and never raised.
    """
    root = Path(data_dir)
    _remove_leftover_artifacts(root)
    journals_dir = root / "journals"
    if not journals_dir.is_dir():
        return 0

    skip_resolved = None
    if skip is not None:
        try:
            skip_resolved = skip.resolve()
        except OSError:
            skip_resolved = skip

    promoted = 0
    for db_path in sorted(journals_dir.glob("*.sqlite")):
        try:
            linked = db_path.is_symlink()
        except OSError:
            continue
        if linked:
            continue
        if _is_skipped(db_path, skip_resolved):
            continue
        if _crashed_state(db_path) != "crashed":
            continue
        if _promote_one(root, db_path):
            promoted += 1
    return promoted


def _is_skipped(db_path: Path, skip_resolved: Path | None) -> bool:
    """Whether *db_path* is the journal of the caller, or may be."""
    if skip_resolved is None:
        return False
    try:
        return db_path.resolve() == skip_resolved
    except OSError:
        return True


def _promote_one(root: Path, db_path: Path) -> bool:
    """Move one crashed journal and its artifacts to ``crash-dumps/``. True when that worked."""
    crash_path: Path | None = None
    artifact_root: Path | None = None
    try:
        with journal_file_claim(db_path, blocking=False) as claimed:
            if not claimed or _crashed_state(db_path) != "crashed":
                return False
            if db_path.is_symlink():
                return False
            crash_path, artifact_root = reserve_crash_dump_paths(root, db_path.stem)
            _copy_journal_to_crash_dump(db_path, crash_path)
            if not snapshot_crash_dump_artifacts(root, db_path, artifact_root):
                raise OSError("Crash artifact snapshot was incomplete")
            if _remove_journal(db_path):
                remove_session_artifacts(root, db_path.stem)
                logger.info("Swept crashed journal %s -> %s", db_path, crash_path)
                return True
            # The dump is a copy of a journal that we cannot remove, so the next sweep would make
            # one more. When only a file next to it is left, the dump is all there is.
            if db_path.exists():
                discard_crash_dump(crash_path, artifact_root)
    except (OSError, sqlite3.DatabaseError):
        if crash_path is not None and artifact_root is not None:
            discard_crash_dump(crash_path, artifact_root)
        logger.warning("Failed to promote crashed journal %s", db_path, exc_info=True)
        return False
    return False


def _remove_leftover_artifacts(root: Path) -> None:
    """Finish a sweep that died after it removed a journal and before it removed the artifacts.

    They are left over when the session has a crash dump, with its own copy, and no journal.
    """
    try:
        folders = list((root / "artifacts").iterdir())
    except OSError:
        return
    for folder in folders:
        db_path = root / "journals" / f"{folder.name}.sqlite"
        if db_path.exists() or not (root / "crash-dumps" / db_path.name).exists():
            continue
        # A session that opens its journal right now has the claim, so its artifacts stay.
        with journal_file_claim(db_path, blocking=False) as claimed:
            if claimed and not db_path.exists():
                remove_session_artifacts(root, folder.name)


def _remove_journal(db_path: Path) -> bool:
    """Delete *db_path* and its WAL/SHM sidecars; False on failure."""
    try:
        if db_path.is_symlink():
            return False
        if not db_path.exists():
            return False
        db_path.unlink()
        for suffix in SQLITE_SIDECAR_SUFFIXES:
            Path(str(db_path) + suffix).unlink(missing_ok=True)
    except OSError:
        logger.warning("Failed to remove swept journal %s", db_path, exc_info=True)
        return False
    return True
