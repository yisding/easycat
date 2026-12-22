"""SQLite journal replicated through a Litestream sidecar process."""

from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import quote, unquote, urlparse, urlsplit, urlunsplit

from easycat.runtime.journal_sqlite import SqliteJournal
from easycat.runtime.records import ErrorInfo, JournalRecord, JournalRecordKind
from easycat.teardown_budgets import (
    JOURNAL_LITESTREAM_KILL_TIMEOUT_S,
    JOURNAL_LITESTREAM_STDERR_JOIN_TIMEOUT_S,
    JOURNAL_LITESTREAM_TERMINATE_TIMEOUT_S,
)
from easycat.validation.redaction import RedactionPolicy

logger = logging.getLogger(__name__)


def _sanitize_replica_url(url: str) -> str:
    """Return ``scheme://host`` from a replica URL, stripping path and credentials."""
    try:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.hostname or ''}"
    except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
        return "<unparseable>"


# Litestream reads a replica credential from the environment when the URL and
# config file do not carry one.  Both S3 families are set together: litestream
# ranks ``AWS_*`` above ``LITESTREAM_*``, so an ambient ``AWS_ACCESS_KEY_ID``
# inherited from the parent would otherwise outrank the credentials the URL
# carried.
_S3_CREDENTIAL_ENV_VARS: Final = (
    ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"),
    ("LITESTREAM_ACCESS_KEY_ID", "LITESTREAM_SECRET_ACCESS_KEY"),
)


def _split_replica_credentials(url: str) -> tuple[str, dict[str, str]]:
    """Split a replica URL into an argv-safe URL and sidecar credential env vars.

    A process's command line is world-readable for its whole lifetime — ``ps``,
    ``/proc/<pid>/cmdline`` — so litestream's documented
    ``scheme://KEY:SECRET@host/path`` form must not reach argv.
    ``/proc/<pid>/environ`` is readable only by the process owner, so the
    environment is the safe hand-off, and it is the mechanism litestream
    documents (gh 1068).

    Only schemes with a documented credential environment variable are
    rewritten.  ``sftp`` has none, so its URL is returned unchanged and the
    caller warns rather than silently breaking replication.  For ``abs`` only
    the account *key* moves: the account name is not a secret and litestream
    still needs it in the URL.
    """
    parsed = urlsplit(url)
    if not parsed.password:
        return url, {}
    userinfo, _, host = parsed.netloc.rpartition("@")
    raw_user, _, raw_password = userinfo.partition(":")
    password = unquote(raw_password)
    scheme = parsed.scheme.lower()
    if scheme == "s3":
        access_key = unquote(raw_user)
        env = {
            var: value
            for key_var, secret_var in _S3_CREDENTIAL_ENV_VARS
            for var, value in ((key_var, access_key), (secret_var, password))
        }
        netloc = host
    elif scheme == "abs":
        env = {"LITESTREAM_AZURE_ACCOUNT_KEY": password}
        netloc = f"{raw_user}@{host}"
    else:
        return url, {}
    # ``host`` is sliced from the original netloc, so its case and port survive
    # verbatim (``urlsplit().hostname`` would lowercase them).
    return urlunsplit(parsed._replace(netloc=netloc)), env


def _session_replica_url(base_url: str, session_id: str) -> str:
    """Namespace a replica root by session without disturbing URL options."""
    parsed = urlsplit(base_url)
    session_path = f"{quote(session_id, safe='')}.sqlite"
    path = f"{parsed.path.rstrip('/')}/{session_path}"
    return urlunsplit(parsed._replace(path=path))


class LitestreamSqliteJournal:
    """SqliteJournal with a Litestream sidecar for WAL replication.

    Delegates all journal operations to an inner ``SqliteJournal``.  On
    construction, starts ``litestream replicate`` pointing at the SQLite
    DB file.  If the ``litestream`` binary is not on ``$PATH``, logs a
    warning and degrades to plain ``SqliteJournal`` (no crash).
    """

    writes_block = True

    def __init__(
        self,
        session_id: str,
        *,
        data_dir: str | Path | None = None,
        replica_url: str | None = None,
        retention_mode: Literal["archive", "delete"] = "archive",
        redaction: RedactionPolicy = "secrets",
    ) -> None:
        self._inner = SqliteJournal(
            session_id,
            data_dir=data_dir,
            retention_mode=retention_mode,
            redaction=redaction,
        )
        replica_root = replica_url or os.environ.get("EASYCAT_JOURNAL_LITESTREAM_REPLICA", "")
        self._replica_url = _session_replica_url(replica_root, session_id) if replica_root else ""
        self._sidecar: subprocess.Popen[bytes] | None = None
        self._litestream_available = False
        self._stderr_thread: threading.Thread | None = None

        if not self._replica_url:
            logger.warning(
                "LitestreamSqliteJournal: no replica URL configured "
                "(set EASYCAT_JOURNAL_LITESTREAM_REPLICA); running as plain SQLite"
            )
            return

        litestream_bin = shutil.which("litestream")
        if litestream_bin is None:
            logger.warning(
                "LitestreamSqliteJournal: litestream binary not found on PATH; "
                "degrading to plain SqliteJournal"
            )
            return

        self._litestream_available = True
        safe_url = _sanitize_replica_url(self._replica_url)
        argv_url, credential_env = _split_replica_credentials(self._replica_url)
        sidecar_env: dict[str, str] | None = None
        if credential_env:
            if any("\x00" in value for value in credential_env.values()):
                # A ``%00`` in the URL decodes to a NUL, which no environment
                # value may contain: ``Popen`` would raise ``ValueError`` and
                # take journal construction down with it. Such a credential
                # cannot authenticate anyway, so name it and degrade the same
                # way a missing binary does.
                logger.warning(
                    "LitestreamSqliteJournal: replica credential contains a NUL byte "
                    "(a percent-encoded %%00); it cannot be passed to the sidecar. "
                    "Degrading to plain SqliteJournal"
                )
                self._litestream_available = False
                return
            sidecar_env = {**os.environ, **credential_env}
        elif urlsplit(self._replica_url).password:
            logger.warning(
                "LitestreamSqliteJournal: the %s replica URL embeds a password and "
                "litestream documents no credential environment variable for that "
                "scheme, so it stays on the sidecar's command line where any local "
                "user can read it via `ps`. Prefer a credential-free URL plus "
                "litestream's own environment contract, or an external litestream "
                "sidecar with a config file.",
                urlsplit(self._replica_url).scheme or "replica",
            )
        try:
            # ``shell=False`` with an argv list: no shell parses these, so an
            # argument cannot be reinterpreted as a command and ``shlex.quote``
            # would be meaningless here.  ``litestream_bin`` comes from
            # ``shutil.which``, and ``argv_url`` is now credential-free.
            self._sidecar = subprocess.Popen(
                [
                    litestream_bin,
                    "replicate",
                    str(self._inner.db_path),
                    argv_url,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=sidecar_env,
            )
            # Drain stderr on a daemon thread so a full OS pipe buffer can never
            # block (and silently stall) the sidecar, and so replication errors
            # surface in the logs instead of being lost.
            if self._sidecar.stderr is not None:
                self._stderr_thread = threading.Thread(
                    target=self._drain_stderr,
                    args=(self._sidecar.stderr,),
                    daemon=True,
                    name="litestream-stderr",
                )
                self._stderr_thread.start()
            logger.info(
                "Journal: backend=sqlite+litestream replica=%s pid=%d path=%s",
                safe_url,
                self._sidecar.pid,
                self._inner.db_path,
            )
        except (OSError, ValueError) as exc:
            # ``ValueError`` covers ``Popen`` rejecting an argument or an
            # environment value outright; a journal must degrade rather than
            # fail construction for a replica-target problem.
            logger.warning(
                "LitestreamSqliteJournal: failed to start sidecar (%s); "
                "degrading to plain SqliteJournal",
                exc,
            )
            self._sidecar = None
            self._litestream_available = False

    # ── Delegated ExecutionJournal interface ──────────────────────

    def append(
        self,
        kind: JournalRecordKind,
        name: str,
        session_id: str,
        turn_id: str | None = None,
        data: dict[str, Any] | None = None,
        error: ErrorInfo | None = None,
        tags: frozenset[str] = frozenset(),
        input_ref: str | None = None,
        output_ref: str | None = None,
    ) -> int:
        return self._inner.append(
            kind,
            name,
            session_id,
            turn_id,
            data,
            error,
            tags,
            input_ref,
            output_ref,
        )

    def read(self, start: int = 0, limit: int | None = None) -> list[JournalRecord]:
        return self._inner.read(start=start, limit=limit)

    def slice(
        self,
        *,
        kind: JournalRecordKind | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
        name: str | None = None,
        tags: frozenset[str] | None = None,
    ) -> list[JournalRecord]:
        return self._inner.slice(
            kind=kind,
            session_id=session_id,
            turn_id=turn_id,
            name=name,
            tags=tags,
        )

    def slice_by_stage(self, stage_name: str) -> list[JournalRecord]:
        # Delegate so ``JournalView.filter_by_stage`` finds the indexed lookup
        # instead of falling back to deserializing every record (gh 1026).
        return self._inner.slice_by_stage(stage_name)

    def flush(self) -> None:
        self._inner.flush()

    def finalize(self) -> None:
        self._inner.finalize()

    def close(self) -> None:
        self._stop_sidecar()
        self._inner.close()

    @property
    def latest_sequence(self) -> int:
        return self._inner.latest_sequence

    @property
    def degraded(self) -> bool:
        return self._inner.degraded

    @property
    def db_path(self) -> Path:
        return self._inner.db_path

    # ── Internals ────────────────────────────────────────────────

    @staticmethod
    def _drain_stderr(stream: Any) -> None:
        """Forward litestream sidecar stderr to the logger until EOF."""
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    logger.warning("litestream: %s", line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def _stop_sidecar(self) -> None:
        if self._sidecar is None:
            return
        try:
            self._sidecar.send_signal(signal.SIGTERM)
            self._sidecar.wait(timeout=JOURNAL_LITESTREAM_TERMINATE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            self._sidecar.kill()
            self._sidecar.wait(timeout=JOURNAL_LITESTREAM_KILL_TIMEOUT_S)
        except OSError:
            pass
        finally:
            # The drain thread closes the pipe on EOF; join it so the fd is
            # released before we drop our reference to the process.
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=JOURNAL_LITESTREAM_STDERR_JOIN_TIMEOUT_S)
                self._stderr_thread = None
            if self._sidecar.stderr is not None:
                try:
                    self._sidecar.stderr.close()
                except OSError:
                    pass
            self._sidecar = None
