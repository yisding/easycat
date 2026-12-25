"""``Session.run()``, ``Session.wait_ended()`` and ``SessionManager.run()``.

A conversation is over when the caller leaves, when the bot ends the call, or
when somebody stops the session. Each way to wait for that has to notice all
three, and to leave nothing behind.
"""

from __future__ import annotations

import asyncio
import contextlib
import time

import pytest

from easycat.config import create_text_session
from easycat.server.session_manager import SessionManager
from easycat.session import _session as session_module
from easycat.session.actions import EndCallAction, SessionActions
from tests.session.test_playout_tail import (
    _REPLY_FRAMES,
    _TTS,
    _Agent,
    _BufferingFarEnd,
    _Call,
    _until,
)


class _NoLine(_BufferingFarEnd):
    async def connect(self) -> None:
        raise ConnectionError("no line")


class _StuckLine(_BufferingFarEnd):
    """Ignores being cancelled while it connects, until ``answers`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.dialled = asyncio.Event()
        self.answers = asyncio.Event()

    async def connect(self) -> None:
        self.dialled.set()
        while not self.answers.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await self.answers.wait()


class _SlowAgent:
    async def run(self, _text: str) -> str:
        await asyncio.sleep(30)
        return "too late"


def _call_that_the_bot_ends() -> _Call:
    actions = SessionActions()
    return _Call(
        agent=_Agent(lambda: actions.enqueue(EndCallAction())),
        session_actions=actions,
    )


async def _speaking(**overrides: object) -> tuple[_Call, asyncio.Task[None]]:
    """A call driven by ``run()``, two frames into a reply."""
    call = _Call(**{"tts": _TTS(_REPLY_FRAMES, pace_s=0.005), **overrides})
    running = asyncio.create_task(call.session.run())
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)
    return call, running


def _heard_all_of(call: _Call) -> bool:
    return len(call.far_end.sent) == _REPLY_FRAMES and call.far_end.unheard_ms < 25


# ── The caller leaves ──────────────────────────────────────────────


async def test_run_returns_when_the_caller_leaves_before_saying_anything() -> None:
    call = _Call()
    running = asyncio.create_task(call.session.run())
    await _until(lambda: call.session.is_running)

    call.far_end.caller_hangs_up()

    await asyncio.wait_for(running, 1)
    assert call.session._closed
    assert call.session.journal.read()


async def test_run_returns_when_the_caller_leaves_while_the_agent_thinks() -> None:
    call = _Call(agent=_SlowAgent())
    running = asyncio.create_task(call.session.run())
    call.far_end.caller_speaks()
    await _until(lambda: call.session._tts_scheduler.active_turn_task)

    call.far_end.caller_hangs_up()

    await asyncio.wait_for(running, 1)
    assert call.session._closed


async def test_run_returns_when_the_caller_leaves_during_a_reply() -> None:
    call, running = await _speaking(tts=_TTS(200, pace_s=0.02))

    call.far_end.caller_hangs_up()

    await asyncio.wait_for(running, 1)
    assert call.session._closed
    assert len(call.far_end.sent) < 200


async def test_wait_ended_returns_when_the_caller_leaves() -> None:
    async with _Call() as call:
        waiting = asyncio.create_task(call.session.wait_ended())
        await asyncio.sleep(0.02)
        assert not waiting.done()

        call.far_end.caller_hangs_up()

        await asyncio.wait_for(waiting, 1)
        assert not call.session.is_running
        assert not call.session._closed  # the block closes it


async def test_session_started_again_after_the_caller_left_waits_for_the_next_one() -> None:
    call = _Call()
    await call.session.start()
    call.far_end.caller_hangs_up()
    await asyncio.wait_for(call.session.wait_ended(), 1)

    await call.session.start()
    ended = asyncio.create_task(call.session.wait_ended())
    call.far_end.caller_speaks()
    await call.reply_sent()
    assert not ended.done()

    call.far_end.caller_hangs_up()
    await asyncio.wait_for(ended, 1)
    await call.session.stop()


# ── The bot ends the call ──────────────────────────────────────────


async def test_run_returns_once_the_caller_has_heard_the_bots_goodbye() -> None:
    call = _call_that_the_bot_ends()
    running = asyncio.create_task(call.session.run())

    call.far_end.caller_speaks()

    await asyncio.wait_for(running, 3)
    assert _heard_all_of(call)
    assert call.session._closed


async def test_leaving_the_block_after_wait_ended_keeps_the_bots_goodbye() -> None:
    async with _call_that_the_bot_ends() as call:
        call.far_end.caller_speaks()
        await asyncio.wait_for(call.session.wait_ended(), 3)

    assert _heard_all_of(call)


# ── Somebody stops the session ─────────────────────────────────────


async def test_run_returns_when_a_stop_from_another_task_has_finished() -> None:
    call, running = await _speaking()
    stopping = asyncio.create_task(call.session.stop())
    await asyncio.sleep(0.05)
    assert not running.done()  # the reply is still being heard

    await asyncio.wait_for(running, 3)
    assert stopping.done()
    assert _heard_all_of(call)


async def test_caller_who_leaves_during_a_stop_ends_the_wait_only_with_that_stop() -> None:
    disconnecting = asyncio.Event()
    may_disconnect = asyncio.Event()

    class _SlowToClose(_BufferingFarEnd):
        async def disconnect(self) -> None:
            disconnecting.set()
            await may_disconnect.wait()

    call = _Call(transport=_SlowToClose(), tts=_TTS(200, pace_s=0.005))
    await call.session.start()
    waiting = asyncio.create_task(call.session.wait_ended())
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)
    stopping = asyncio.create_task(call.session.stop())
    await asyncio.sleep(0)

    call.far_end.caller_hangs_up()
    await disconnecting.wait()
    assert not waiting.done()

    may_disconnect.set()
    await asyncio.wait_for(waiting, 1)
    await stopping


async def test_run_retries_a_stop_that_failed() -> None:
    class _FailsOnce(_BufferingFarEnd):
        failures = 0

        async def disconnect(self) -> None:
            self.failures += 1
            if self.failures == 1:
                raise ConnectionError("line already gone")

    call = _Call(transport=_FailsOnce())
    running = asyncio.create_task(call.session.run())
    await _until(lambda: call.session.is_running)

    with pytest.raises(ConnectionError):
        await call.session.stop()

    await asyncio.wait_for(running, 1)
    assert call.session._closed


async def test_run_stops_by_force_a_session_that_does_not_stop_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call = _Call()

    async def cancel_without_success(_turn: object = None) -> bool:
        return False

    monkeypatch.setattr(call.session._stt_committer, "cancel", cancel_without_success)
    running = asyncio.create_task(call.session.run())
    await _until(lambda: call.session.is_running)

    call.far_end.caller_hangs_up()

    await asyncio.wait_for(running, 1)
    assert call.session._closed


async def test_stopping_twice_is_harmless() -> None:
    call = _Call()
    running = asyncio.create_task(call.session.run())
    await _until(lambda: call.session.is_running)

    await call.session.stop()
    await call.session.stop()

    await asyncio.wait_for(running, 1)
    await asyncio.wait_for(call.session.wait_ended(), 1)
    assert call.session._closed


async def test_text_session_ends_by_stop() -> None:
    session = create_text_session(agent=_Agent(), debug="off")
    waiting = asyncio.create_task(session.wait_ended())
    await session.send_text("hello")
    assert not waiting.done()

    await session.stop()

    await asyncio.wait_for(waiting, 1)


# ── The task running it is cancelled ───────────────────────────────


async def test_cancelling_run_lets_the_caller_hear_the_reply_and_stops() -> None:
    call, running = await _speaking()

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 3)
    assert _heard_all_of(call)
    assert call.session._closed


async def test_cancelling_run_does_not_wait_for_a_caller_who_has_left() -> None:
    call, running = await _speaking(tts=_TTS(200, pace_s=0.02))
    started = time.monotonic()

    running.cancel()
    call.far_end.caller_hangs_up()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 3)
    assert time.monotonic() - started < 1
    assert call.session._closed


# ── The session does not start ─────────────────────────────────────


async def test_run_raises_the_start_failure_and_releases_the_session() -> None:
    call = _Call(transport=_NoLine())

    with pytest.raises(ConnectionError, match="no line"):
        await asyncio.wait_for(call.session.run(), 1)

    assert not call.session.is_running
    assert call.session._closed


# ── Many sessions ──────────────────────────────────────────────────


async def test_manager_tracks_a_session_while_it_runs() -> None:
    manager: SessionManager[str] = SessionManager()
    call = _Call()
    running = asyncio.create_task(manager.run(call.session))
    await _until(lambda: call.session.is_running)
    assert manager.get(call.session.session_id) is call.session

    call.far_end.caller_hangs_up()

    await asyncio.wait_for(running, 1)
    assert manager.active_keys() == ()
    assert call.session._closed


async def test_manager_run_returns_when_stop_all_has_stopped_the_session() -> None:
    manager: SessionManager[str] = SessionManager()
    calls = [_Call(), _Call()]
    running = [asyncio.create_task(manager.run(call.session)) for call in calls]
    await _until(lambda: all(call.session.is_running for call in calls))

    report = await manager.stop_all()

    await asyncio.wait_for(asyncio.gather(*running), 1)
    assert set(report.stopped_keys) == {call.session.session_id for call in calls}
    assert manager.active_keys() == ()


async def test_manager_run_stops_and_untracks_when_cancelled() -> None:
    manager: SessionManager[str] = SessionManager()
    call = _Call(tts=_TTS(_REPLY_FRAMES, pace_s=0.005))
    running = asyncio.create_task(manager.run(call.session))
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)

    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 3)
    assert _heard_all_of(call)
    assert manager.active_keys() == ()
    assert call.session._closed


async def test_manager_run_untracks_and_releases_a_session_that_does_not_start() -> None:
    manager: SessionManager[str] = SessionManager()
    call = _Call(transport=_NoLine())

    with pytest.raises(ConnectionError, match="no line"):
        await asyncio.wait_for(manager.run(call.session), 1)

    assert manager.active_keys() == ()
    assert call.session._closed


async def test_manager_run_leaves_the_next_session_with_the_same_id_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_module, "SESSION_FORCE_START_LOCK_TIMEOUT_S", 0.01)
    manager: SessionManager[str] = SessionManager()
    stuck, following = (
        _Call(transport=line, session_id="line-1") for line in (_StuckLine(), _BufferingFarEnd())
    )
    stuck_run = asyncio.create_task(manager.run(stuck.session))
    await asyncio.wait_for(stuck.far_end.dialled.wait(), 1)
    await manager.stop_all(force=True)
    following_run = asyncio.create_task(manager.run(following.session))
    await _until(lambda: following.session.is_running)

    stuck.far_end.answers.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(stuck_run, 1)

    assert following.session.is_running
    assert manager.get("line-1") is following.session
    await manager.stop_all()
    await asyncio.wait_for(following_run, 1)


async def test_manager_refuses_to_run_a_session_twice() -> None:
    manager: SessionManager[str] = SessionManager()
    call = _Call()
    running = asyncio.create_task(manager.run(call.session))
    await _until(lambda: call.session.is_running)

    with pytest.raises(ValueError, match="already exists"):
        await manager.run(call.session)

    assert call.session.is_running
    await manager.stop_all()
    await asyncio.wait_for(running, 1)
