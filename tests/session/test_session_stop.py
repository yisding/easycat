"""``stop()`` closes everything once, and a stop that failed can be repeated.

The order of its steps is in ``test_session_stop_ordering.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from easycat._internal.provider_errors import ProviderErrorEmitter
from easycat.audio.format import AudioChunk
from easycat.audio.queue import BoundedAudioQueue
from easycat.cancel import CancelToken
from easycat.events import AgentFinal, CallEnded, Error, ErrorStage, Interruption
from easycat.session import _lifecycle
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session._types import TurnState
from easycat.session.actions import SessionActionExecutor
from tests.session._session_core_helpers import (
    FakeSTT,
    FakeTransport,
    FakeTTS,
    FakeVAD,
    Gate,
    TrackingJournal,
    _full_config,
    _make_chunk,
)

both_modes = pytest.mark.parametrize("force", [False, True], ids=["graceful", "force"])


async def test_stop_disconnects_the_transport() -> None:
    transport = FakeTransport()
    session = Session(_full_config(transport=transport))
    await session.start()

    await session.stop()

    assert not session.is_running
    assert transport.disconnected
    assert session.turn_state == TurnState.IDLE


async def test_a_session_that_never_ran_can_be_stopped_twice() -> None:
    session = Session(_full_config())

    await session.stop()
    await session.stop()

    assert session._closed


# ── What it closes ───────────────────────────────────────────────


@both_modes
async def test_stop_closes_each_provider_once(force: bool) -> None:
    closed: list[str] = []

    class Closeable:
        def __init__(self, name: str) -> None:
            super().__init__()
            self._name = name

        def close(self) -> None:
            closed.append(self._name)

    class AsyncCloseable(Closeable):
        async def aclose(self) -> None:
            closed.append(self._name)

    class STT(Closeable, FakeSTT): ...

    class TTS(AsyncCloseable, FakeTTS): ...

    class VAD(Closeable, FakeVAD): ...

    class Filter(AsyncCloseable):
        async def process(self, chunk: AudioChunk) -> AudioChunk:
            return chunk

        def feed_reference(self, chunk: AudioChunk) -> None: ...

    session = Session(
        _full_config(
            stt=STT("stt"),
            tts=TTS("tts"),
            vad=VAD("vad"),
            noise_reducer=Filter("noise reducer"),
            echo_canceller=Filter("echo canceller"),
        )
    )

    await session.stop(force=force)

    assert closed == ["stt", "tts", "vad", "noise reducer", "echo canceller"]


@both_modes
async def test_stop_finalizes_and_closes_the_journal_once(force: bool) -> None:
    journal = TrackingJournal()
    session = Session(_full_config(journal=journal))
    await session.start()

    await session.stop(force=force)

    assert (journal.finalize_calls, journal.close_calls) == (1, 1)


@both_modes
async def test_stop_leaves_the_queue_of_the_caller_open(force: bool) -> None:
    queue = BoundedAudioQueue()
    session = Session(_full_config(outbound_queue=queue))
    await session.start()

    await session.stop(force=force)

    assert await queue.put(_make_chunk())
    assert queue.qsize() == 1


async def test_stop_ends_the_stream_of_an_stt_that_cannot_be_closed() -> None:
    class EndOnlySTT(FakeSTT):
        end_calls = 0

        async def end_stream(self) -> None:
            self.end_calls += 1
            await self._queue.put(None)

    stt = EndOnlySTT()
    session = Session(_full_config(stt=stt))
    session._stt_active = True

    await session.stop(force=True)

    assert stt.end_calls == 1


async def test_stop_releases_the_agents_that_were_replaced() -> None:
    calls: list[str] = []

    class Agent:
        def __init__(self, name: str) -> None:
            self.name = name

        async def rollback_warmup(self) -> None:
            calls.append(f"{self.name} released")
            raise RuntimeError("release failed")

        async def aclose(self) -> None:
            calls.append(f"{self.name} closed")

        async def run(self, text: str) -> str:
            return text

    session = Session(_full_config(agent=Agent("first")))
    session.agent = Agent("second")
    session.agent = Agent("third")
    assert calls == []

    await session.stop()

    assert sorted(calls[:2]) == ["first released", "second released"]
    assert calls[2:] == ["third closed"]


# ── What it lets finish ──────────────────────────────────────────


async def test_a_graceful_stop_lets_the_handlers_of_an_interruption_finish() -> None:
    """They run while the providers and the journal are still open."""
    transport, handler = FakeTransport(), Gate()
    session = Session(_full_config(transport=transport))
    await session.start()
    session._turn = TurnContext("interrupted", CancelToken())
    disconnected_first: list[bool] = []

    async def handle(_event: Interruption) -> None:
        await handler.wait()
        disconnected_first.append(transport.disconnected)

    session.event_bus.subscribe(Interruption, handle)
    assert await session._cancellation.begin_barge_in() is True
    await asyncio.wait_for(handler.reached.wait(), timeout=1)

    stopping = asyncio.create_task(session.stop())
    await asyncio.sleep(0)
    assert not stopping.done()

    handler.open()
    await asyncio.wait_for(stopping, timeout=1)
    assert disconnected_first == [False]
    assert transport.disconnected


async def test_a_forced_stop_still_reports_the_error_of_a_provider() -> None:
    class FailingSTT(ProviderErrorEmitter, FakeSTT):
        _error_stage = ErrorStage.STT
        _provider_error_name = "fake-stt"

        def __init__(self) -> None:
            super().__init__()
            self._init_emit_tasks()

        async def close(self) -> None:
            await self._drain_emit_tasks()

    stt, handler = FailingSTT(), Gate()
    session = Session(_full_config(stt=stt))
    reported: list[str] = []

    async def handle(event: Error) -> None:
        await handler.wait()
        reported.append(str(event.exception))

    session.event_bus.subscribe(Error, handle)
    stt._emit_provider_error(RuntimeError("provider failed"))
    await handler.reached.wait()

    stopping = asyncio.create_task(session.stop(force=True))
    await asyncio.sleep(0)
    handler.open()
    await stopping

    assert reported == ["provider failed"]


async def test_no_turn_begins_while_the_session_stops() -> None:
    class SlowTransport(FakeTransport):
        disconnecting = Gate()

        async def disconnect(self) -> None:
            await self.disconnecting.wait()

    transport = SlowTransport()
    session = Session(_full_config(transport=transport))
    stopping = asyncio.create_task(session.stop())
    await transport.disconnecting.reached.wait()

    for call in (session.start_turn, session.end_turn):
        with pytest.raises(RuntimeError, match="Session is stopping"):
            await call()

    transport.disconnecting.open()
    await stopping
    with pytest.raises(RuntimeError, match="Session has been stopped"):
        await session.start_turn()


# ── A stop that did not finish ───────────────────────────────────


class _OnceBrokenTransport(FakeTransport):
    """The first ``disconnect`` fails, or never ends."""

    def __init__(self, *, hangs: bool) -> None:
        super().__init__()
        self._hangs = hangs
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.disconnecting = Gate()

    async def connect(self) -> None:
        self.connect_calls += 1
        await super().connect()

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        if self.disconnect_calls == 1:
            if not self._hangs:
                raise RuntimeError("disconnect failed")
            await self.disconnecting.wait()
        self.connected = False


@pytest.mark.parametrize("cancelled", [False, True])
async def test_an_unfinished_stop_blocks_a_restart_until_it_is_repeated(cancelled: bool) -> None:
    transport = _OnceBrokenTransport(hangs=cancelled)
    session = Session(_full_config(transport=transport))
    await session.start()

    stopping = asyncio.create_task(session.stop(force=True))
    if cancelled:
        await transport.disconnecting.reached.wait()
        stopping.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await stopping

    assert not session._closed
    with pytest.raises(RuntimeError, match="cleanup is incomplete"):
        await session.start()
    assert transport.connect_calls == 1

    await session.stop(force=True)
    assert session._closed
    assert transport.disconnect_calls == 2
    assert not transport.connected


async def test_a_repeated_stop_closes_what_failed_to_close() -> None:
    class ClosesAtTheSecondTry:
        close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                raise RuntimeError(f"{type(self).__name__} close failed")

    class TTS(ClosesAtTheSecondTry, FakeTTS): ...

    class Agent(ClosesAtTheSecondTry):
        async def run(self, text: str) -> str:
            return text

    tts, agent = TTS(), Agent()
    session = Session(_full_config(tts=tts, agent=agent))
    await session.start()

    with pytest.raises(RuntimeError, match="Agent close failed") as failure:
        await session.stop(force=True)
    assert str(failure.value.__cause__) == "TTS close failed"
    assert not session._closed

    await session.stop(force=True)
    assert session._closed
    assert (agent.close_calls, tts.close_calls) == (2, 2)


async def test_a_repeated_stop_finalizes_the_journal() -> None:
    class OnceBrokenJournal(TrackingJournal):
        def finalize(self) -> None:
            super().finalize()
            if self.finalize_calls == 1:
                raise RuntimeError("finalize failed")

    journal = OnceBrokenJournal()
    session = Session(_full_config(journal=journal))
    await session.start()

    with pytest.raises(RuntimeError, match="finalize failed"):
        await session.stop()
    assert not session._closed

    await session.stop()
    assert session._closed
    assert session.journal.read() == []
    assert (journal.finalize_calls, journal.close_calls) == (2, 1)


# ── Several stops at once ────────────────────────────────────────


async def test_a_forced_stop_takes_over_from_one_that_hangs() -> None:
    transport = _OnceBrokenTransport(hangs=True)
    session = Session(_full_config(transport=transport))
    await session.start()
    graceful = asyncio.create_task(session.stop())
    await asyncio.wait_for(transport.disconnecting.reached.wait(), timeout=1)

    await asyncio.wait_for(session.stop(force=True), timeout=1)

    with pytest.raises(asyncio.CancelledError):
        await graceful
    assert transport.disconnect_calls == 2
    assert session._closed


def _session_that_is_being_stopped() -> tuple[Session, asyncio.Task[Any]]:
    session = Session(_full_config())
    running = asyncio.create_task(asyncio.Event().wait())
    session._lifecycle._stop_task = running
    session._lifecycle._stop_force = False
    return session, running


async def test_a_caller_that_handled_its_cancellation_can_wait_for_a_stop() -> None:
    session, running = _session_that_is_being_stopped()
    waiting = asyncio.Event()

    async def stop_after_a_cancellation() -> int:
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
        waiting.set()
        await session.stop()
        return current.cancelling()

    caller = asyncio.create_task(stop_after_a_cancellation())
    await waiting.wait()
    await asyncio.sleep(0)
    running.cancel()

    # The cancellation of the running stop is not one of the caller.
    assert await caller == 1
    assert session._closed


async def test_a_caller_that_waits_for_a_stop_can_be_cancelled() -> None:
    session, running = _session_that_is_being_stopped()

    async def stop_with_a_cancellation_pending() -> None:
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        await session.stop()

    caller = asyncio.create_task(stop_with_a_cancellation_pending())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, timeout=1)

    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


async def test_the_phone_call_ends_although_its_connection_does_not_close() -> None:
    calls: list[str] = []

    class Phone(SessionActionExecutor):
        async def leave_call(self, session: Session) -> None:
            calls.append("hang up")

    class Transport(FakeTransport):
        async def disconnect(self) -> None:
            calls.append("disconnect")
            raise OSError("the socket is broken")

    session = Session(_full_config(transport=Transport(), action_executors=[Phone()]))
    await session.start()

    with pytest.raises(OSError, match="the socket is broken"):
        await session.stop()

    assert calls == ["hang up", "disconnect"]


async def test_a_phone_provider_that_hangs_does_not_hang_the_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_lifecycle, "SESSION_LEAVE_CALL_TIMEOUT_S", 0.01)
    provider = Gate()
    ended = asyncio.Event()

    class Phone(SessionActionExecutor):
        async def leave_call(self, session: Session) -> None:
            await provider.wait()
            ended.set()

    session = Session(_full_config(action_executors=[Phone()]))
    await session.start()

    await asyncio.wait_for(session.stop(), timeout=1)

    assert "the call may still be open" in caplog.text
    provider.open()
    await asyncio.wait_for(ended.wait(), timeout=1)


async def test_a_handler_that_the_stop_calls_can_stop_the_session() -> None:
    """For example a handler of ``CallEnded``, which the transport emits when it disconnects."""

    class Transport(FakeTransport):
        async def disconnect(self) -> None:
            await super().disconnect()
            await session.event_bus.emit(CallEnded(call_sid="call-1"))

    session = Session(_full_config(transport=Transport()))
    session.on(CallEnded, lambda _event: session.stop())
    await session.start()

    await asyncio.wait_for(session.stop(), timeout=1)

    assert session._closed


@pytest.mark.parametrize("owner", ["voice turn", "text turn", "early agent work"])
async def test_a_turn_can_stop_its_own_session(owner: str) -> None:
    """The stop cancels the other work, and not the task that it runs in."""
    session = Session(_full_config())
    scope = session._runtime_scope
    sibling = scope.create_task("sibling", asyncio.Event().wait())
    stopped: list[bool] = []

    async def stop(_event: AgentFinal) -> None:
        await session.stop(force=True)
        stopped.append(True)

    session.event_bus.subscribe(AgentFinal, stop)

    async def turn() -> None:
        current = asyncio.current_task()
        if owner == "voice turn":
            session._tts_scheduler.active_turn_task = current
        elif owner == "text turn":
            session._application_turns._active_text_turn = current
        else:
            session._preemptive._task = current
        await session.event_bus.emit(AgentFinal(text="done"))

    await asyncio.wait_for(scope.create_task("on_turn_ended", turn()), timeout=1)

    assert stopped == [True]
    assert session._closed
    assert sibling.cancelled()
    assert scope.empty
