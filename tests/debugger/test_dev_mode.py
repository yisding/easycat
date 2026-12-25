"""Dev mode: when the page opens by itself, and the sessions it lists."""

from __future__ import annotations

import gc
import logging
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY

import pytest

from easycat import DebugConfig, Session
from easycat.debugger import dev
from easycat.debugger._dev_routes import PickedSession
from easycat.debugger.session_registry import LiveSessionSummary, SessionIndex
from easycat.journal.records import ErrorInfo, JournalRecordKind
from tests._sessions import make_app, make_session, make_text_session

from ._server_helpers import HEADERS, debugger_client


@pytest.fixture(autouse=True)
def sessions(monkeypatch: pytest.MonkeyPatch) -> SessionIndex:
    """Start each test like a new process that is not in dev mode."""
    monkeypatch.delenv("EASYCAT_DEV", raising=False)
    monkeypatch.setattr(dev, "_listing", False)
    monkeypatch.setattr(dev, "_opened", False)
    index = SessionIndex()
    monkeypatch.setattr(dev, "live_sessions", index)
    return index


# ── The list ─────────────────────────────────────────────────────


def _listed(sessions: SessionIndex) -> list[str]:
    return [summary.session_id for summary in sessions.list()]


def test_the_list_keeps_no_session_alive() -> None:
    sessions = SessionIndex()
    session = make_text_session()
    registry_id = sessions.register(session)
    assert _listed(sessions) == [session.session_id]
    assert sessions.get(registry_id) is session
    version = sessions.version()

    del session
    gc.collect()
    assert sessions.version() > version
    assert sessions.list() == []
    assert sessions.get(registry_id) is None


def test_the_version_changes_with_the_list() -> None:
    sessions = SessionIndex()
    session = make_text_session()
    versions = [sessions.version()]
    registry_id = sessions.register(session)
    versions.append(sessions.version())
    sessions.unregister(registry_id)
    versions.append(sessions.version())
    sessions.unregister(registry_id)
    versions.append(sessions.version())
    assert versions == [0, 1, 2, 2]


def test_the_list_can_be_used_from_many_threads() -> None:
    sessions = SessionIndex()
    held = [make_text_session() for _ in range(64)]

    def use(session: Session) -> None:
        sessions.register(session)
        sessions.list()
        sessions.version()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(use, held))
    assert sorted(_listed(sessions)) == sorted(session.session_id for session in held)


@pytest.mark.parametrize(
    ("turn_state", "activity"),
    [("idle", "idle"), ("listening", "idle"), ("agent", "active"), ("bot_speaking", "active")],
)
def test_a_session_in_the_middle_of_a_turn_is_active(turn_state: str, activity: str) -> None:
    session: Any = SimpleNamespace(
        session_id="call-1",
        is_running=True,
        turn_state=turn_state,
        journal=SimpleNamespace(latest_sequence=7),
    )
    assert LiveSessionSummary.of("s1", session).to_dict() == {
        "registry_id": "s1",
        "session_id": "call-1",
        "is_running": True,
        "turn_state": turn_state,
        "activity": activity,
        "last_sequence": 7,
    }


# ── Which sessions are listed ────────────────────────────────────


def test_without_dev_mode_no_session_is_listed(sessions: SessionIndex) -> None:
    held = make_session(debug="light")
    assert _listed(sessions) == []
    del held


@pytest.mark.parametrize("how", ["environment", "run"])
def test_dev_mode_lists_every_session(
    sessions: SessionIndex, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Under pytest the page stays closed. The sessions are listed anyway."""
    if how == "environment":
        monkeypatch.setenv("EASYCAT_DEV", "1")
    else:
        dev.maybe_launch_dev_registry_ui(dev=True)
    held = [make_session(debug="off"), make_session()]
    assert _listed(sessions) == [session.session_id for session in held]


async def test_a_session_leaves_the_list_when_it_ends(
    sessions: SessionIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EASYCAT_DEV", "1")
    async with make_session() as session:
        assert _listed(sessions) == [session.session_id]
    assert _listed(sessions) == []


# ── When the page opens ──────────────────────────────────────────


@pytest.fixture
def launch(monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """Start a bot at a terminal. Returns how often the page has opened."""
    ports: list[int] = []
    monkeypatch.setattr(dev, "_launch_dev_ui", lambda *, port: ports.append(port))

    def start(*, dev_mode: bool = True, terminal: bool = True, **environment: str) -> int:
        for name in ("PYTEST_CURRENT_TEST", "EASYCAT_DEBUGGER_DISABLE", "CI"):
            monkeypatch.delenv(name, raising=False)
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr("sys.stderr.isatty", lambda: terminal, raising=False)
        dev.maybe_launch_dev_registry_ui(dev=dev_mode)
        return len(ports)

    return start


def test_the_page_opens_once_in_a_process(launch: Callable[..., int]) -> None:
    assert [launch(), launch()] == [1, 1]


def test_the_environment_turns_dev_mode_on(launch: Callable[..., int]) -> None:
    assert launch(dev_mode=False) == 0
    assert launch(dev_mode=False, EASYCAT_DEV="0") == 0
    assert launch(dev_mode=False, EASYCAT_DEV="true") == 1


@pytest.mark.parametrize(
    ("where", "count"),
    [
        ({"EASYCAT_DEBUGGER_DISABLE": "1"}, 0),
        ({"EASYCAT_DEBUGGER_DISABLE": "yes"}, 0),
        ({"EASYCAT_DEBUGGER_DISABLE": "0"}, 1),
        ({"EASYCAT_DEBUGGER_DISABLE": "false"}, 1),
        ({"CI": "1"}, 0),
        ({"PYTEST_CURRENT_TEST": "x"}, 0),
        ({"terminal": False}, 0),
    ],
)
def test_the_page_stays_closed_where_nobody_sees_it(
    launch: Callable[..., int], where: dict[str, Any], count: int
) -> None:
    assert launch(**where) == count


@pytest.mark.parametrize(
    ("debug", "dev_mode", "kept"),
    [
        ("light", True, "full"),
        ("light", None, "light"),
        # A choice made with DebugConfig, or against recording, wins over dev mode.
        (DebugConfig(), True, DebugConfig()),
        ("off", True, "off"),
    ],
)
def test_dev_mode_records_to_disk(debug: Any, dev_mode: bool | None, kept: Any) -> None:
    from easycat._launch import places, runner

    launch = runner._prepare(
        make_app(debug=debug), places.TEXT, per_session=None, feedback="off", dev=dev_mode
    )
    assert launch.app.debug == kept


# ── The port ─────────────────────────────────────────────────────


@pytest.fixture
def taken_port() -> Any:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        yield listener.getsockname()[1]


def test_the_next_free_port_is_used(monkeypatch: pytest.MonkeyPatch, taken_port: int) -> None:
    monkeypatch.setattr(dev, "_PORTS", range(taken_port, taken_port + 5))
    port = dev._dev_port()
    assert port is not None
    assert port > taken_port


def test_without_a_free_port_the_page_does_not_open(
    launch: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
    taken_port: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(dev, "_PORTS", range(taken_port, taken_port + 1))
    assert launch() == 0
    assert f"ports {taken_port} to {taken_port} are taken" in caplog.text


@pytest.mark.parametrize(
    ("wanted", "port"), [("9999", 9999), ("0", 1234), ("-1", 1234), ("70000", 1234), ("x", 1234)]
)
def test_the_environment_can_name_the_port(
    monkeypatch: pytest.MonkeyPatch, wanted: str, port: int
) -> None:
    monkeypatch.setenv("EASYCAT_DEV_DEBUGGER_PORT", wanted)
    monkeypatch.setattr(dev, "_PORTS", [1234])
    monkeypatch.setattr(dev, "port_is_free", lambda _host, _port: True)
    assert dev._dev_port() == port


# ── Opening it ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "tab"), [(None, True), ("", True), ("1", True), ("0", False), ("false", False)]
)
def test_the_browser_tab_can_be_switched_off(
    monkeypatch: pytest.MonkeyPatch, value: str | None, tab: bool
) -> None:
    if value is None:
        monkeypatch.delenv("EASYCAT_DEBUGGER_OPEN_BROWSER", raising=False)
    else:
        monkeypatch.setenv("EASYCAT_DEBUGGER_OPEN_BROWSER", value)
    started: list[dict[str, Any]] = []
    monkeypatch.setattr(dev, "serve_live_sessions", lambda _sessions, **how: started.append(how))
    dev._launch_dev_ui(port=8765)
    assert started == [{"host": "127.0.0.1", "port": 8765, "open_browser": tab}]


@pytest.mark.parametrize(
    ("error", "level", "text"),
    [
        (OSError("port busy"), logging.WARNING, "The debugger did not open: port busy"),
        (RuntimeError("no aiohttp"), logging.WARNING, "The debugger did not open: no aiohttp"),
        (KeyError("bug"), logging.ERROR, "The debugger did not open"),
    ],
)
def test_the_bot_runs_on_when_the_page_cannot_open(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    level: int,
    text: str,
) -> None:
    def fail(*_args: Any, **_how: Any) -> None:
        raise error

    monkeypatch.setattr(dev, "serve_live_sessions", fail)
    dev._launch_dev_ui(port=8765)
    [record] = caplog.records
    assert (record.levelno, record.getMessage()) == (level, text)


# ── The routes ───────────────────────────────────────────────────


def _log(session: Session, name: str, *, turn_id: str = "t1", error: str | None = None) -> None:
    session._journal.append(
        kind=JournalRecordKind.EVENT,
        name=name,
        session_id=session.session_id,
        turn_id=turn_id,
        error=ErrorInfo(type="Boom", message=error) if error else None,
    )


async def _answer(client: Any, path: str) -> Any:
    return await (await client.get(path)).json()


async def _pick(client: Any, registry_id: Any) -> Any:
    return await client.post("/api/dev/select", json={"registry_id": registry_id}, headers=HEADERS)


async def test_every_panel_shows_the_picked_session() -> None:
    pytest.importorskip("aiohttp")
    sessions = SessionIndex()
    held = {name: make_text_session() for name in ("alpha", "beta")}
    ids = {name: sessions.register(session) for name, session in held.items()}
    for name, session in held.items():
        _log(session, name)

    async with debugger_client(PickedSession(sessions)) as client:
        assert (await _answer(client, "/api/dev/sessions"))["active_session"] is None
        assert (await _answer(client, "/api/records"))["total"] == 0
        assert (await _answer(client, "/api/manifest"))["is_live"] is True
        for name, registry_id in ids.items():
            answer = await (await _pick(client, registry_id)).json()
            assert answer == {"active_session": registry_id}
            records = (await _answer(client, "/api/records"))["records"]
            assert records[-1]["name"] == name
            assert len((await _answer(client, "/api/turns"))["turns"]) == 1
            manifest = await _answer(client, "/api/manifest")
            assert manifest["dev_mode"] is True
            assert manifest["session_id"] == held[name].session_id
            exported = await client.post("/api/export?turn=t1", headers=HEADERS)
            assert exported.status == 200


async def test_the_only_session_is_picked_by_itself() -> None:
    pytest.importorskip("aiohttp")
    sessions = SessionIndex()
    session = make_text_session()
    registry_id = sessions.register(session)
    async with debugger_client(PickedSession(sessions)) as client:
        assert (await _answer(client, "/api/dev/sessions"))["active_session"] == registry_id
        assert (await _pick(client, None)).status == 200


@pytest.mark.parametrize(
    ("body", "status"),
    [(b"not json", 400), (b"[1, 2]", 400), (b'{"registry_id": 5}', 400)]
    + [(b'{"registry_id": "nope"}', 404)],
)
async def test_a_pick_that_makes_no_sense_is_refused(body: bytes, status: int) -> None:
    pytest.importorskip("aiohttp")
    async with debugger_client(PickedSession(SessionIndex())) as client:
        response = await client.post("/api/dev/select", data=body, headers=HEADERS)
        assert response.status == status
        assert (await response.json())["error_code"]


async def test_the_overview_finds_the_session_in_trouble(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("aiohttp")
    sessions = SessionIndex()
    async with debugger_client(PickedSession(sessions)) as client:
        assert (await _answer(client, "/api/dev/overview"))["sessions"] == []

        trouble, calm, broken = (make_text_session() for _ in range(3))
        for session in (trouble, calm, broken):
            sessions.register(session)
        _log(trouble, "failed", error="no answer")
        _log(calm, "fine")
        _log(calm, "fine", turn_id="t2")

        def unreadable(*_args: Any, **_part: Any) -> None:
            raise RuntimeError("closed")

        monkeypatch.setattr(broken._journal, "read", unreadable)
        answer = await _answer(client, "/api/dev/overview")
    counts = {s["session_id"]: (s["turn_count"], s["error_count"]) for s in answer["sessions"]}
    assert counts == {
        trouble.session_id: (1, 1),
        calm.session_id: (2, 0),
        broken.session_id: (0, 0),
    }
    assert answer["summary"] == {
        "sessions_total": 3,
        "sessions_running": 0,
        "active_turns": ANY,
        "errors_total": 1,
    }


async def test_a_page_for_one_session_has_no_list() -> None:
    pytest.importorskip("aiohttp")
    from easycat.debugger._sources import SessionSource

    async with debugger_client(SessionSource(make_text_session())) as client:
        for path in ("/api/dev/sessions", "/api/dev/overview"):
            assert (await client.get(path)).status == 404
