"""``record_to``: write a debug bundle of each session when it stops."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from easycat import DebugConfig
from easycat.journal import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.session._types import SessionParts
from tests._fakes import FakeTransport
from tests._sessions import make_app, make_session, make_text_session


def _bundles(path: Path, session_id: str) -> list[Path]:
    return list(path.glob(f"{session_id}-*.zip"))


@pytest.fixture
def _restore_easycat_logger():
    logger = logging.getLogger("easycat")
    handlers = logger.handlers[:]
    level = logger.level
    propagate = logger.propagate
    try:
        yield
    finally:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate


@pytest.mark.parametrize("where", ["text", FakeTransport()], ids=["text", "voice"])
async def test_the_journal_is_in_the_data_directory_under_the_session_id(
    where: Any, tmp_path: Path
) -> None:
    app = make_app(debug=DebugConfig(level="full", data_dir=tmp_path / "tenant-a"))

    session = app.session(where, session_id="call-1")
    try:
        assert session.session_id == "call-1"
        assert (tmp_path / "tenant-a" / "journals" / "call-1.sqlite").is_file()
        assert not (tmp_path / "journals").exists()
    finally:
        await session.stop(force=True)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("path_type", [str, Path])
async def test_a_text_session_is_recorded_when_it_stops(
    path_type: type, force: bool, tmp_path: Path
) -> None:
    session = make_text_session(record_to=path_type(tmp_path))

    await session.stop(force=force)

    # The time in the name keeps two runs with the same id apart.
    assert len(_bundles(tmp_path, session.session_id)) == 1


async def test_a_voice_session_is_recorded_when_it_stops(tmp_path: Path) -> None:
    session = make_session(record_to=tmp_path, debug="full")

    await session.stop()

    assert len(_bundles(tmp_path, session.session_id)) == 1


async def test_record_to_exports_via_async_with(tmp_path: Path) -> None:
    """``async with session:`` exits through stop(force=True) and must record."""
    session = make_text_session(record_to=tmp_path)

    async with session:
        pass

    assert len(_bundles(tmp_path, session.session_id)) == 1


async def test_record_to_is_noop_when_debug_off(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    _restore_easycat_logger,
) -> None:
    """With debug='off' there is no journal, so recording is skipped."""
    target = tmp_path / "runs"
    logging.getLogger("easycat").propagate = True
    with caplog.at_level(logging.WARNING, logger="easycat.session._session"):
        session = make_text_session(debug="off", record_to=target)

    await session.stop()
    assert not target.exists()
    assert "debug journaling is disabled" in caplog.text


async def test_record_to_creates_missing_dir(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "recordings"
    assert not target.exists()

    session = make_text_session(record_to=target)
    await session.stop()

    assert target.exists()
    assert len(_bundles(target, session.session_id)) == 1


async def test_record_to_export_failure_does_not_mask_stop(
    tmp_path: Path,
) -> None:
    """If the export raises, teardown must still complete normally."""

    session = make_text_session(record_to=tmp_path)

    def _fail_export(path: str) -> None:
        raise RuntimeError("bundle write failed")

    session.export_debug_bundle = _fail_export  # type: ignore[method-assign]

    # Should not raise — record_to export failures do not mask teardown.
    await session.stop(force=True)


def test_record_to_keeps_session_teardown_methods_unpatched(tmp_path: Path) -> None:
    session = make_text_session(record_to=tmp_path)

    assert "stop" not in vars(session)


async def test_record_to_sanitizes_low_level_session_id_path_components(
    tmp_path: Path,
) -> None:
    target = tmp_path / "intended"
    escape = tmp_path / "escape"
    session = Session(
        SessionParts(
            journal=InMemoryRingBuffer(),
            record_to=target,
            session_id="../escape/owned",
            runtime_mode="text_session",
        )
    )

    await session.stop()

    bundles = list(target.glob("__-escape-owned-*.zip"))
    assert len(bundles) == 1
    assert bundles[0].parent == target
    assert not escape.exists()


async def test_record_to_sanitizes_low_level_absolute_session_id(
    tmp_path: Path,
) -> None:
    target = tmp_path / "intended"
    absolute_session_id = str(tmp_path / "escape" / "owned")
    session = Session(
        SessionParts(
            journal=InMemoryRingBuffer(),
            record_to=target,
            session_id=absolute_session_id,
            runtime_mode="text_session",
        )
    )

    await session.stop()

    bundles = list(target.glob("*-escape-owned-*.zip"))
    assert len(bundles) == 1
    assert bundles[0].parent == target
    assert not (tmp_path / "escape").exists()


async def test_record_to_sanitizes_low_level_windows_drive_session_id(
    tmp_path: Path,
) -> None:
    target = tmp_path / "intended"
    session = Session(
        SessionParts(
            journal=InMemoryRingBuffer(),
            record_to=target,
            session_id=r"C:\escape\owned",
            runtime_mode="text_session",
        )
    )

    await session.stop()

    bundles = list(target.glob("C-escape-owned-*.zip"))
    assert len(bundles) == 1
    assert bundles[0].parent == target
    assert ":" not in bundles[0].name


async def test_record_to_distinguishes_ids_with_same_sanitized_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from easycat.session import _debug_backends

    class _FixedDateTime:
        @classmethod
        def now(cls, tz):
            return datetime(2026, 7, 26, 12, 0, tzinfo=UTC)

    monkeypatch.setattr(_debug_backends, "datetime", _FixedDateTime)
    sessions = [
        Session(
            SessionParts(
                journal=InMemoryRingBuffer(),
                record_to=tmp_path,
                session_id=session_id,
                runtime_mode="text_session",
            )
        )
        for session_id in ("tenant:a", "tenant-a")
    ]

    for session in sessions:
        await session.stop()

    bundles = _bundles(tmp_path, "tenant-a")
    assert len(bundles) == 2
    assert len({bundle.name for bundle in bundles}) == 2
