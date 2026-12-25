"""The bot falls silent at once, and what is left to do does not hold up the caller."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.agents.base import AgentBridgeEvent
from easycat.cancel import CancelToken
from easycat.events import AgentFinal, BotStartedSpeaking, BotStoppedSpeaking, Interruption
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecordKind
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session._types import TurnState
from easycat.session.turn_manager import TurnManagerState
from tests.session._session_core_helpers import (
    FakeTransport,
    FakeTTS,
    Gate,
    _full_config,
    _make_chunk,
)
from tests.session._session_streaming_helpers import (
    HeldOpenTransport,
    ScriptedAgent,
    make_voice_session,
    text_reply,
)


class _SlowClearTransport(FakeTransport):
    """The first ``clear_audio`` waits at a gate."""

    def __init__(self) -> None:
        super().__init__()
        self.clearing = Gate()

    async def clear_audio(self) -> None:
        await super().clear_audio()
        if self.clear_calls == 1:
            await self.clearing.wait()


async def _speaking_session(
    transport: FakeTransport | None = None, tts: FakeTTS | None = None
) -> tuple[Session, TurnContext]:
    """The bot says something in a turn that is not over."""
    session = Session(
        _full_config(
            transport=transport or FakeTransport(),
            tts=tts or FakeTTS(),
            journal=InMemoryRingBuffer(),
        )
    )
    turn = TurnContext("interrupted", CancelToken())
    session._turn = turn
    session._turn_manager.begin_application_turn(turn.id, turn.cancel_token)
    await session._turn_manager.bot_started_speaking()
    return session, turn


@pytest.mark.parametrize("command", ["cancel_turn", "reset_state"])
async def test_a_turn_can_be_cancelled(command: str) -> None:
    session, turn = await _speaking_session()

    await getattr(session, command)()

    assert session.turn_state == TurnState.IDLE
    assert turn.cancel_token.is_cancelled


async def test_the_agent_can_finish_a_reply_that_nobody_hears() -> None:
    silenced = asyncio.Event()

    class SlowAgent(ScriptedAgent):
        async def invoke(self, *args: Any) -> AsyncIterator[AgentBridgeEvent]:
            async for event in super().invoke(*args):
                yield event
                await silenced.wait()

    session = make_voice_session(
        SlowAgent(*text_reply("First sentence. ", "Second sentence.")),
        transport=HeldOpenTransport([_make_chunk()] * 3),
    )
    speaking, settled = asyncio.Event(), asyncio.Event()
    finals: list[str] = []
    session.on(BotStartedSpeaking, lambda _event: speaking.set())
    session.on(BotStoppedSpeaking, lambda _event: settled.set())
    session.on(AgentFinal, lambda event: finals.append(event.text))

    async with session:
        await asyncio.wait_for(speaking.wait(), timeout=1)
        await session.cancel_tts_playback()
        silenced.set()
        await asyncio.wait_for(settled.wait(), timeout=1)

        assert finals == ["First sentence. Second sentence."]
        assert session._config.tts.synthesized_texts == ["First sentence. "]
        assert session.turn_state == TurnState.IDLE


every_way = pytest.mark.parametrize(
    "command", ["cancel_turn", "cancel_tts_playback", "reset_state"]
)


@every_way
async def test_audio_that_waits_to_be_sent_goes_first(command: str) -> None:
    """Else the session sends more while the transport drops what it holds."""
    transport = _SlowClearTransport()
    session, _turn = await _speaking_session(transport)
    await session._outbound_queue.put(_make_chunk())

    silencing = asyncio.create_task(getattr(session, command)())
    await asyncio.wait_for(transport.clearing.reached.wait(), timeout=1)
    assert session._outbound_queue.empty()
    await session._audio_output._drain_outbound_audio()
    assert transport.sent == []

    transport.clearing.open()
    await silencing


@every_way
async def test_a_transport_that_cannot_clear_is_not_waited_for(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("easycat.session._cancellation.SESSION_BARGE_IN_CUTOFF_TIMEOUT_S", 0.01)
    session, _turn = await _speaking_session(_SlowClearTransport())

    await asyncio.wait_for(getattr(session, command)(), timeout=1)


# ── The caller interrupts ────────────────────────────────────────


async def test_an_interruption_is_reported_once() -> None:
    session, turn = await _speaking_session()
    interruptions: list[Interruption] = []
    session.event_bus.subscribe(Interruption, interruptions.append)

    await session.cancel_turn(barge_in=True)

    assert [event.turn_id for event in interruptions] == [turn.id]
    controls = [r for r in session.journal.read() if r.kind == JournalRecordKind.CONTROL]
    assert [(record.name, record.turn_id) for record in controls] == [("interruption", turn.id)]


async def test_the_caller_does_not_wait_for_the_handlers_of_the_application() -> None:
    transport, slow_handler = FakeTransport(), Gate()
    session, turn = await _speaking_session(transport)

    async def handle(_event: Interruption) -> None:
        await slow_handler.wait()

    session.event_bus.subscribe(Interruption, handle)

    assert await asyncio.wait_for(session._cancellation.begin_barge_in(), timeout=1) is True

    assert transport.clear_calls == 1
    assert turn.cancel_token.is_cancelled
    await asyncio.wait_for(slow_handler.reached.wait(), timeout=1)
    assert session._runtime_scope.tasks("barge_in_cleanup")

    slow_handler.open()
    await session._runtime_scope.drain("barge_in_cleanup")


async def test_the_caller_does_not_wait_for_a_transport_that_cannot_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("easycat.session._cancellation.SESSION_BARGE_IN_CUTOFF_TIMEOUT_S", 0.01)
    session, _turn = await _speaking_session(_SlowClearTransport())

    assert await asyncio.wait_for(session._cancellation.begin_barge_in(), timeout=1) is True

    await session._runtime_scope.drain("barge_in_cleanup")


# ── The next turn begins while the last one is cancelled ─────────


@pytest.mark.parametrize("command", ["cancel_turn", "cancel_tts_playback"])
async def test_the_next_turn_survives_the_end_of_a_cancellation(command: str) -> None:
    class TTS(FakeTTS):
        cancelled = False

        async def cancel(self) -> None:
            self.cancelled = True

    transport, tts = _SlowClearTransport(), TTS()
    session, turn = await _speaking_session(transport, tts)
    session._is_running = True
    manager = session._turn_manager

    cancelling = asyncio.create_task(getattr(session, command)())
    await asyncio.wait_for(transport.clearing.reached.wait(), timeout=1)
    if command == "cancel_tts_playback":
        # The next turn speaks through the same TTS.
        assert tts.cancelled
    await manager._handle_speech_start()
    successor, stt_task = session._turn, session._stt_committer.stt_task
    assert successor is not None and successor is not turn
    assert stt_task is not None
    if command == "cancel_tts_playback":
        # The bot may even speak again before the transport is done.
        manager._transition(TurnManagerState.BOT_SPEAKING, reason="test", observe=False)
    state = manager.state

    transport.clearing.open()
    await cancelling

    assert session._turn is successor
    assert manager.state is state
    assert not successor.cancel_token.is_cancelled
    assert session._stt_committer.stt_task is stt_task
    assert not stt_task.done()
    await session.stop(force=True)


async def test_the_next_turn_survives_before_it_has_a_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn manager opens a turn first, and only then ends the turn before it."""
    transport, starting = _SlowClearTransport(), Gate()
    session, turn = await _speaking_session(transport)
    session._is_running = True
    cancel_early_reply = session._preemptive.cancel

    async def cancel_slowly() -> None:
        if not starting.reached.is_set():
            await starting.wait()
        await cancel_early_reply()

    monkeypatch.setattr(session._preemptive, "cancel", cancel_slowly)
    cancelling = asyncio.create_task(session.cancel_turn())
    await asyncio.wait_for(transport.clearing.reached.wait(), timeout=1)
    next_turn = asyncio.create_task(session._turn_manager._handle_speech_start())
    await asyncio.wait_for(starting.reached.wait(), timeout=1)

    transport.clearing.open()
    await cancelling
    starting.open()
    await next_turn

    assert session._turn is not None and session._turn is not turn
    assert not session._turn.cancel_token.is_cancelled
    assert session._turn_manager.state is TurnManagerState.USER_SPEAKING
    await session.stop(force=True)


async def test_a_turn_that_gets_its_context_during_its_cancellation_is_cancelled() -> None:
    """The turn manager opens a turn before the session has a context for it."""
    transport = _SlowClearTransport()
    session = Session(_full_config(transport=transport))
    token = CancelToken()
    session._turn_manager.begin_application_turn("late", token)

    cancelling = asyncio.create_task(session.cancel_turn())
    await asyncio.wait_for(transport.clearing.reached.wait(), timeout=1)
    session._turn = TurnContext("late", token)
    transport.clearing.open()
    await cancelling

    assert session._turn is None
    assert session._turn_manager.state is TurnManagerState.IDLE
