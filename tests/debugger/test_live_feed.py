"""What the page hears about a running session, over its WebSocket."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiohttp")

from easycat import Session
from easycat.debugger import _live_feed
from easycat.debugger._dev_routes import PickedSession
from easycat.debugger._live_feed import LiveFeed, _Follower
from easycat.debugger._sources import DebuggerSource, SessionSource
from easycat.debugger.session_registry import SessionIndex
from easycat.journal.records import JournalRecordKind
from tests._sessions import make_text_session

from ._server_helpers import debugger_client, open_recording, record_call


def _write(session: Session, *names: str) -> None:
    for name in names:
        session._journal.append(
            kind=JournalRecordKind.EVENT, name=name, session_id=session.session_id
        )


def _sent(messages: list[dict[str, Any]]) -> list[str]:
    """Return the names of the records in *messages*."""
    return [r["name"] for m in messages if m["type"] == "records" for r in m["records"]]


@pytest.fixture
def session() -> Session:
    return make_text_session()


def test_each_record_is_sent_once(session: Session) -> None:
    follower = _Follower(SessionSource(session))
    _write(session, "first")
    news = follower.news()
    assert [message["type"] for message in news] == ["snapshot", "records"]
    assert _sent(news)[-1] == "first"
    assert follower.news() == []

    _write(session, "second", "third")
    assert _sent(follower.news()) == ["second", "third"]


def test_a_burst_arrives_in_parts(session: Session, monkeypatch) -> None:
    monkeypatch.setattr(_live_feed, "_RECORDS_PER_MESSAGE", 2)
    follower = _Follower(SessionSource(session))
    while follower.news():
        pass
    _write(session, "a", "b", "c")
    assert _sent(follower.news()) == ["a", "b"]
    # Nothing new was written, and the rest still follows.
    news = follower.news()
    assert [message["type"] for message in news] == ["records"]
    assert _sent(news) == ["c"]


def test_a_look_at_a_quiet_session_does_not_read_the_journal(
    session: Session, monkeypatch
) -> None:
    source = SessionSource(session)
    follower = _Follower(source)
    follower.news()

    def read(*_args: Any) -> None:
        pytest.fail("the journal was read")

    monkeypatch.setattr(source, "records", read)
    monkeypatch.setattr(source, "records_after", read)
    assert follower.news() == []


def test_the_first_look_at_an_empty_page_has_a_snapshot() -> None:
    assert _Follower(DebuggerSource()).news() == [{"type": "snapshot"}]


def test_another_session_starts_from_its_first_record() -> None:
    sessions = SessionIndex()
    one, two = make_text_session(), make_text_session()
    first, second = sessions.register(one), sessions.register(two)
    source = PickedSession(sessions)
    source.pick(first)
    follower = _Follower(source)
    _write(one, "from one", "from one")
    assert [m["type"] for m in follower.news()] == ["sessions", "snapshot", "records"]

    _write(two, "from two")
    source.pick(second)
    news = follower.news()
    assert [message["type"] for message in news] == ["reset", "snapshot", "records"]
    assert _sent(news)[-1] == "from two"


def test_the_list_of_sessions_is_sent_when_it_changes() -> None:
    sessions = SessionIndex()
    source = PickedSession(sessions)
    follower = _Follower(source)
    assert follower.news()[0] == {"type": "sessions", "sessions": [], "active_session": None}
    session = make_text_session()
    registry_id = sessions.register(session)
    news = {message["type"]: message for message in follower.news()}
    assert [s["session_id"] for s in news["sessions"]["sessions"]] == [session.session_id]
    # The only session is picked by itself.
    assert news["sessions"]["active_session"] == registry_id
    assert "reset" in news


async def test_the_page_hears_the_news_over_its_websocket(session: Session) -> None:
    async with (
        debugger_client(SessionSource(session)) as client,
        client.ws_connect("/ws") as ws,
    ):
        assert await ws.receive_json(timeout=2) == {"type": "snapshot"}
        # What a page sends is ignored, and does not end the feed.
        await ws.send_str("not json")
        _write(session, "news")
        heard: list[str] = []
        while "news" not in heard:
            heard += _sent([await ws.receive_json(timeout=2)])


async def test_a_recording_has_no_feed(tmp_path: Path) -> None:
    async with debugger_client(open_recording(await record_call(tmp_path))) as client:
        assert (await client.get("/ws")).status == 405


async def test_the_server_closes_every_socket_when_it_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from aiohttp import web

    closed: list[tuple[int, bytes]] = []

    class _Socket:
        async def close(self, *, code: int, message: bytes) -> None:
            closed.append((code, message))

    class _Broken(_Socket):
        async def close(self, *, code: int, message: bytes) -> None:
            raise RuntimeError("close failed")

    feed = LiveFeed(DebuggerSource(), web=web)
    feed.websockets.update({_Socket(), _Broken(), _Socket()})
    await asyncio.wait_for(feed.shutdown(None), 2)

    assert closed == [(1001, b"server shutdown")] * 2
    assert feed.websockets == set()
    assert "Could not close a WebSocket of the debugger" in caplog.text
    assert "close failed" in caplog.text
