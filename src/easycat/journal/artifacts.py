"""Where the audio and the other large payloads of a session are kept.

A payload is stored under the SHA-256 of its bytes, which is its *ref*. A journal record names
it in ``input_ref`` or ``output_ref``, so the record itself stays small.

A session has one store and one writer: the process that holds its journal.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from easycat._internal.private_files import mkdir_private, path_is_link_or_reparse
from easycat._internal.session_id import validate_session_id
from easycat.journal._artifact_files import bytes_below, delete_file, open_file, write_file

logger = logging.getLogger(__name__)

__all__ = [
    "ArtifactStore",
    "ArtifactWriteReceipt",
    "FilesystemArtifactStore",
    "InMemoryArtifactStore",
    "SnapshotArtifactStore",
    "is_artifact_ref",
    "remove_session_artifacts",
]

_REF = re.compile(r"[0-9a-f]{64}")
_MAX_CLEANUP_TOKENS = 1_000


def is_artifact_ref(value: object) -> bool:
    return isinstance(value, str) and _REF.fullmatch(value) is not None


@runtime_checkable
class ArtifactStore(Protocol):
    """Keeps large payloads under the hash of their content.

    Set ``writes_block = True`` on a store whose ``put`` waits for a disk or a network. Its
    writes then run in a worker thread and do not hold up the audio.

    A store may also have ``put_with_cleanup_token`` and ``delete_if_cleanup_token``, as the
    stores in this module do. Without them, a payload whose write was cancelled stays stored.
    """

    def put(self, payload: bytes) -> str:
        """Store *payload* and return its ref, or ``""`` when that failed. Never raises."""
        ...

    def get(self, ref: str) -> bytes | None: ...

    def get_head_tail(self, ref: str, *, byte_cap: int, align: int = 1) -> bytes | None:
        """Return at most the first and the last *byte_cap* bytes of a payload, joined.

        *align* is the size of an audio frame in bytes. Both parts then hold whole frames, so
        that what follows the cut still decodes.
        """
        ...

    def has(self, ref: str) -> bool: ...

    def delete(self, ref: str) -> None: ...

    def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ArtifactWriteReceipt:
    """The result of a write. Only a payload that was new has a *cleanup_token*."""

    ref: str
    created: bool
    cleanup_token: str | None


def _head_and_tail(size: int, byte_cap: int, align: int) -> tuple[slice, slice]:
    """Return what :meth:`ArtifactStore.get_head_tail` reads of *size* bytes."""
    if byte_cap <= 0 or size <= 2 * byte_cap:
        return slice(0, size), slice(size, size)
    frame = max(1, align)
    end = size - size % frame
    start = end - byte_cap + (byte_cap - end) % frame
    return slice(0, byte_cap - byte_cap % frame), slice(start, max(start, end))


class _CappedStore:
    """The size limit and the cleanup tokens. A subclass keeps the payloads.

    When the store is full it refuses new payloads. It does not drop old ones, because journal
    records refer to them.
    """

    _current_bytes: int | None = None  # None until the first write

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._cap_warned = False
        self._cleanup_tokens: dict[str, str] = {}
        self._lock = threading.Lock()

    def put(self, payload: bytes) -> str:
        return self.put_with_cleanup_token(payload).ref

    def put_with_cleanup_token(self, payload: bytes) -> ArtifactWriteReceipt:
        """Store *payload*. The caller can undo it with ``delete_if_cleanup_token``."""
        ref = hashlib.sha256(payload).hexdigest()
        try:
            with self._lock:
                # From here on somebody else counts on these bytes too.
                self._cleanup_tokens.pop(ref, None)
                if self.has(ref):
                    return ArtifactWriteReceipt(ref, created=False, cleanup_token=None)
                stored = self._prepare() if self._current_bytes is None else self._current_bytes
                if stored + len(payload) > self._max_bytes:
                    self._warn_once_about_the_cap()
                    return ArtifactWriteReceipt("", created=False, cleanup_token=None)
                self._write(ref, payload)
                self._current_bytes = stored + len(payload)
                token = self._cleanup_tokens[ref] = uuid.uuid4().hex
                if len(self._cleanup_tokens) > _MAX_CLEANUP_TOKENS:
                    # A token is used right after its write or not at all.
                    del self._cleanup_tokens[next(iter(self._cleanup_tokens))]
        except OSError:
            logger.warning("Could not store artifact %s", ref, exc_info=True)
            return ArtifactWriteReceipt("", created=False, cleanup_token=None)
        return ArtifactWriteReceipt(ref, created=True, cleanup_token=token)

    def delete(self, ref: str) -> None:
        with self._lock:
            self._delete_locked(ref)

    def delete_if_cleanup_token(self, ref: str, cleanup_token: str) -> bool:
        """Undo a write, unless the same payload has been stored again since."""
        with self._lock:
            return self._cleanup_tokens.get(ref) == cleanup_token and self._delete_locked(ref)

    def _delete_locked(self, ref: str) -> bool:
        self._cleanup_tokens.pop(ref, None)
        size = self._delete(ref) if is_artifact_ref(ref) else None
        if size is None:
            return False
        if self._current_bytes is not None:
            self._current_bytes -= size
        return True

    def _warn_once_about_the_cap(self) -> None:
        if not self._cap_warned:
            self._cap_warned = True
            logger.warning(
                "%s reached max_bytes %d; refusing new artifacts "
                "(raise max_bytes or capture less audio)",
                type(self).__name__,
                self._max_bytes,
            )

    def has(self, ref: str) -> bool:
        raise NotImplementedError

    def _prepare(self) -> int:
        """Get ready for the first write, and return how many bytes are stored already."""
        return 0

    def _write(self, ref: str, payload: bytes) -> None:
        raise NotImplementedError

    def _delete(self, ref: str) -> int | None:
        """Delete a payload and return its size, or None when it is still there or never was."""
        raise NotImplementedError


class _MemoryReads:
    _store: dict[str, bytes]

    def get(self, ref: str) -> bytes | None:
        return self._store.get(ref)

    def get_head_tail(self, ref: str, *, byte_cap: int, align: int = 1) -> bytes | None:
        data = self._store.get(ref)
        if data is None:
            return None
        head, tail = _head_and_tail(len(data), byte_cap, align)
        return data[head] + data[tail]

    def has(self, ref: str) -> bool:
        return ref in self._store


class SnapshotArtifactStore(_MemoryReads):
    """The payloads of a stopped session, to read only."""

    def __init__(self, store: dict[str, bytes]) -> None:
        self._store = dict(store)

    def put(self, payload: bytes) -> str:
        return ""

    def delete(self, ref: str) -> None:
        pass

    def close(self) -> None:
        pass


class InMemoryArtifactStore(_MemoryReads, _CappedStore):
    """Keeps payloads in memory. The journal deletes each one with the last record that uses it."""

    def __init__(self, *, max_bytes: int = 50 * 1024 * 1024) -> None:
        super().__init__(max_bytes)
        self._store = {}
        self._current_bytes = 0

    def _write(self, ref: str, payload: bytes) -> None:
        self._store[ref] = payload

    def _delete(self, ref: str) -> int | None:
        data = self._store.pop(ref, None)
        return None if data is None else len(data)

    def snapshot(self) -> SnapshotArtifactStore:
        """Return a copy that outlives this store."""
        with self._lock:
            return SnapshotArtifactStore(self._store)

    def close(self) -> None:
        with self._lock:
            self._store.clear()
            self._cleanup_tokens.clear()
            self._current_bytes = 0


class FilesystemArtifactStore(_CappedStore):
    """Keeps payloads in ``<data folder>/artifacts/<session_id>/<ref[:2]>/<ref>.bin``.

    Only the owner can read the files. Creating a store does not touch the disk.
    """

    writes_block = True

    def __init__(
        self,
        session_id: str,
        *,
        data_dir: str | Path | None = None,
        max_bytes: int = 512_000_000,
    ) -> None:
        super().__init__(max_bytes)
        root = Path(data_dir) if data_dir else Path(os.environ.get("EASYCAT_DATA_DIR", ".easycat"))
        self._dir = root / "artifacts" / validate_session_id(session_id)

    def _path(self, ref: str) -> Path:
        return self._dir / ref[:2] / f"{ref}.bin"

    def _open(self, ref: str) -> int | None:
        if not is_artifact_ref(ref):
            return None
        try:
            return open_file(self._path(ref))
        except OSError:
            return None

    def get(self, ref: str) -> bytes | None:
        return self.get_head_tail(ref, byte_cap=0)

    def get_head_tail(self, ref: str, *, byte_cap: int, align: int = 1) -> bytes | None:
        fd = self._open(ref)
        if fd is None:
            return None
        try:
            with open(fd, "rb") as file:
                head, tail = _head_and_tail(os.fstat(fd).st_size, byte_cap, align)
                data = file.read(head.stop)
                file.seek(tail.start)
                return data + file.read(tail.stop - tail.start)
        except OSError:
            return None

    def has(self, ref: str) -> bool:
        fd = self._open(ref)
        if fd is None:
            return False
        os.close(fd)
        return True

    def _prepare(self) -> int:
        stored = bytes_below(self._dir, ".bin")
        mkdir_private(self._dir.parent)
        mkdir_private(self._dir)
        return stored

    def _write(self, ref: str, payload: bytes) -> None:
        write_file(self._path(ref), payload)

    def _delete(self, ref: str) -> int | None:
        fd = self._open(ref)
        if fd is None:
            return None
        size = os.fstat(fd).st_size
        os.close(fd)
        try:
            delete_file(self._path(ref))
        except OSError:
            logger.warning("Could not delete artifact %s", ref, exc_info=True)
            return None
        return size

    def close(self) -> None:
        pass


def remove_session_artifacts(root: Path, session_id: str) -> None:
    """Delete the artifacts of a session. A link stays, and so does what it points to."""
    folder = root / "artifacts" / session_id
    if path_is_link_or_reparse(folder.parent) or path_is_link_or_reparse(folder):
        return
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Could not delete the artifacts in %s", folder, exc_info=True)
