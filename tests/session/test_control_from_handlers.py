"""Event handlers that stop, cancel or prompt the session from inside a turn."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from easycat.events import (
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Error,
)
from easycat.session._session import Session
from easycat.session.turn_manager import TurnManagerState
from tests.session._session_streaming_helpers import (
    FastDoneAgent,
    HeldOpenTransport,
    _chunk,
    make_voice_session,
)


async def test_graceful_stop_from_bot_stopped_speaking_handler_completes() -> None:
    """The handler runs in a child of the turn's task, so ``stop()`` must not wait for that."""
    session = make_voice_session(
        FastDoneAgent(), transport=HeldOpenTransport(chunks=[_chunk(), _chunk()])
    )
    handler_stop_done = asyncio.Event()
    errors: list[Error] = []
    session.event_bus.subscribe(Error, errors.append)

    async def _stop_from_handler(_event: BotStoppedSpeaking) -> None:
        await session.stop()
        handler_stop_done.set()

    session.event_bus.subscribe(BotStoppedSpeaking, _stop_from_handler)

    await session.start()
    try:
        await asyncio.wait_for(handler_stop_done.wait(), timeout=2.0)
        turn_task = session._tts_scheduler.active_turn_task
        if turn_task is not None:
            await asyncio.wait_for(asyncio.shield(turn_task), timeout=2.0)
    finally:
        await asyncio.wait_for(session.stop(force=True), timeout=2.0)

    assert not session.is_running
    assert errors == []


async def _handler_cancel_turn(session: Session) -> None:
    await session.cancel_turn()


async def _handler_prompt_agent(session: Session) -> None:
    assert await session.prompt_agent("Say bye.", speak=False) == "Quick reply."


async def _handler_force_stop(session: Session) -> None:
    await session.stop(force=True)


@pytest.mark.parametrize(
    ("speaking_event", "action"),
    [
        (BotStoppedSpeaking, _handler_cancel_turn),
        (BotStoppedSpeaking, _handler_prompt_agent),
        (BotStoppedSpeaking, _handler_force_stop),
        (BotStartedSpeaking, _handler_cancel_turn),
        (BotStartedSpeaking, _handler_force_stop),
    ],
    ids=[
        "stopped-cancel_turn",
        "stopped-prompt_agent",
        "stopped-force_stop",
        "started-cancel_turn",
        "started-force_stop",
    ],
)
async def test_turn_control_from_bot_speaking_handler_settles(
    speaking_event: type[BotStartedSpeaking | BotStoppedSpeaking],
    action: Callable[[Session], Awaitable[None]],
) -> None:
    """The handler runs in a child of the turn's task, which these calls cancel."""
    session = make_voice_session(
        FastDoneAgent(), transport=HeldOpenTransport(chunks=[_chunk(), _chunk()])
    )
    handler_done = asyncio.Event()
    handler_errors: list[BaseException] = []
    errors: list[Error] = []
    session.event_bus.subscribe(Error, errors.append)

    async def _handler(_event: object) -> None:
        try:
            await action(session)
        except BaseException as exc:
            handler_errors.append(exc)
            raise
        finally:
            handler_done.set()

    session.event_bus.subscribe(speaking_event, _handler)

    await session.start()
    try:
        await asyncio.wait_for(handler_done.wait(), timeout=2.0)
        turn_task = session._tts_scheduler.active_turn_task
        assert turn_task is not None
        done, _ = await asyncio.wait({turn_task}, timeout=2.0)
        assert turn_task in done, "on_turn_ended task never settled after the handler"
        assert session._turn_manager.state is TurnManagerState.IDLE
    finally:
        await asyncio.wait_for(session.stop(force=True), timeout=2.0)

    assert handler_errors == []
    assert errors == []
    assert not session.is_running


async def _handler_graceful_stop(session: Session) -> None:
    await session.stop()


async def _handler_reset_state(session: Session) -> None:
    await session.reset_state()


@pytest.mark.parametrize(
    "speaking_event",
    [BotStoppedSpeaking, BotStartedSpeaking],
    ids=["stopped", "started"],
)
@pytest.mark.parametrize(
    ("action", "stops_session"),
    [
        (_handler_force_stop, True),
        (_handler_graceful_stop, True),
        (_handler_cancel_turn, False),
        (_handler_reset_state, False),
    ],
    ids=["force_stop", "graceful_stop", "cancel_turn", "reset_state"],
)
async def test_turn_control_from_spoken_prompt_handler_settles(
    speaking_event: type[BotStartedSpeaking | BotStoppedSpeaking],
    action: Callable[[Session], Awaitable[None]],
    stops_session: bool,
) -> None:
    """The handler runs in a child of the prompt's task, which these calls must not cancel."""
    session = make_voice_session(FastDoneAgent(), transport=HeldOpenTransport(chunks=[]))
    handler_done = asyncio.Event()
    handler_calls = 0
    handler_errors: list[BaseException] = []
    errors: list[Error] = []
    session.event_bus.subscribe(Error, errors.append)

    async def _handler(_event: object) -> None:
        nonlocal handler_calls
        handler_calls += 1
        if handler_calls > 1:
            return
        try:
            await action(session)
        except BaseException as exc:
            handler_errors.append(exc)
            raise
        finally:
            handler_done.set()

    session.event_bus.subscribe(speaking_event, _handler)

    await session.start()
    prompt = asyncio.create_task(session.prompt_agent("Say hi.", speak=True))
    try:
        # Well under the 5 s that a graceful stop gives a prompt.
        await asyncio.wait_for(handler_done.wait(), timeout=2.0)
        assert await asyncio.wait_for(prompt, timeout=2.0) == "Quick reply."
        assert session._turn_manager.state is TurnManagerState.IDLE
        assert session._application_turns.active_application_prompt is None
    finally:
        if not prompt.done():
            prompt.cancel()
        await asyncio.wait_for(session.stop(force=True), timeout=2.0)

    assert handler_errors == []
    assert errors == []
    if stops_session:
        assert session._closed
