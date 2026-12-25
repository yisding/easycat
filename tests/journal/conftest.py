"""Journals and artifact stores that close when the test ends."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from pathlib import Path

import pytest

from easycat.journal import SqliteJournal
from easycat.journal.artifacts import FilesystemArtifactStore


@pytest.fixture
def open_journal(tmp_path: Path) -> Iterator[Callable[..., SqliteJournal]]:
    with ExitStack() as opened:

        def open_one(session_id: str = "sess", **settings: object) -> SqliteJournal:
            journal = SqliteJournal(session_id, data_dir=tmp_path, **settings)
            opened.callback(journal.close)
            return journal

        yield open_one


@pytest.fixture
def open_store(tmp_path: Path) -> Iterator[Callable[..., FilesystemArtifactStore]]:
    with ExitStack() as opened:

        def open_one(session_id: str = "sess", **settings: object) -> FilesystemArtifactStore:
            store = FilesystemArtifactStore(session_id, data_dir=tmp_path, **settings)
            opened.callback(store.close)
            return store

        yield open_one


@pytest.fixture
def permissive_umask() -> Iterator[None]:
    """The usual umask, with which a file is readable by every user."""
    old = os.umask(0o022)
    yield
    os.umask(old)
