"""``start()`` prepares the providers before the first audio, and a failed one can be repeated."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest

from easycat.audio.format import AudioChunk
from easycat.events import EventBus, TurnStarted
from easycat.journal import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.session._types import TurnState
from easycat.session.actions import SessionActionExecutor
from tests.session._session_core_helpers import (
    FakeTransport,
    Gate,
    WarmupSTT,
    WarmupTransport,
    WarmupTTS,
    _full_config,
)


class _Transport(FakeTransport):
    """Counts its calls, and hears nothing until it is disconnected."""

    def __init__(self) -> None:
        super().__init__()
        self.connect_calls = 0
        self.disconnect_calls = 0
        self._disconnected = asyncio.Event()

    async def connect(self) -> None:
        self.connect_calls += 1
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.connected = False
        self._disconnected.set()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        await self._disconnected.wait()
        for chunk in self.chunks:
            yield chunk


async def test_the_providers_are_warm_before_the_microphone_is_on() -> None:
    """Else the microphone fills its queue while a model loads."""
    calls: list[str] = []
    journal = InMemoryRingBuffer()
    session = Session(
        _full_config(
            stt=WarmupSTT(calls),
            tts=WarmupTTS(calls),
            transport=WarmupTransport(calls),
            journal=journal,
        )
    )

    async with session:
        await asyncio.sleep(0)

    assert sorted(calls[:2]) == ["stt.warmup", "tts.warmup"]
    assert calls[2:] == ["transport.connect", "transport.warmup", "transport.receive"]
    # One record for the providers, and one for the transport.
    records = [record for record in journal.read() if record.name == "warmup_completed"]
    warmed = [[c["component"] for c in (record.data or {})["components"]] for record in records]
    assert warmed == [["stt", "tts", "audio_resampling", "agent"], ["transport"]]


async def test_a_session_starts_once() -> None:
    class SlowTransport(_Transport):
        connecting = Gate()

        async def connect(self) -> None:
            await super().connect()
            await self.connecting.wait()

    transport = SlowTransport()
    session = Session(_full_config(transport=transport))
    assert not session.is_running
    assert session.turn_state == TurnState.IDLE

    starts = asyncio.gather(session.start(), session.start())
    await transport.connecting.reached.wait()
    transport.connecting.open()
    await starts
    await session.start()

    assert session.is_running
    assert transport.connect_calls == 1
    assert session._audio_input.task is not None
    assert session._audio_output.task is not None
    await session.stop(force=True)


# ── A start that fails ───────────────────────────────────────────


async def test_a_session_can_start_after_a_failed_start() -> None:
    class FlakyTransport(_Transport):
        async def connect(self) -> None:
            await super().connect()
            if self.connect_calls == 1:
                raise RuntimeError("boom")

    calls: list[str] = []

    class Agent:
        async def warmup(self) -> None:
            calls.append("warm up")

        async def rollback_warmup(self) -> None:
            calls.append("roll back")

        async def aclose(self) -> None:
            calls.append("close")

        async def run(self, text: str) -> str:
            return text

    session = Session(_full_config(agent=Agent(), transport=FlakyTransport()))

    with pytest.raises(RuntimeError, match="boom"):
        await session.start()

    assert not session.is_running
    assert session._audio_input.task is None
    assert session._audio_output.task is None
    assert calls == ["warm up", "roll back"]

    await session.start()
    assert session.is_running
    await session.stop()
    assert calls == ["warm up", "roll back", "warm up", "close"]


async def test_a_start_that_cannot_be_undone_blocks_the_next_one() -> None:
    class BrokenTransport(_Transport):
        async def warmup(self) -> None:
            raise OSError("transport warmup failed")

        async def disconnect(self) -> None:
            await super().disconnect()
            if self.disconnect_calls == 1:
                self.connected = True
                raise RuntimeError("rollback disconnect failed")

    transport = BrokenTransport()
    bus = EventBus()
    observed: list[TurnStarted] = []
    external = bus.subscribe(TurnStarted, observed.append)
    session = Session(_full_config(transport=transport, event_bus=bus))

    with pytest.raises(OSError, match="transport warmup failed") as failure:
        await session.start()

    assert str(failure.value.__cause__) == "rollback disconnect failed"
    # The session took its own handlers off the bus, and no others.
    assert session._event_subscriptions == []
    assert external.active
    assert bus._handlers[TurnStarted] == [observed.append]

    with pytest.raises(RuntimeError, match="cleanup is incomplete"):
        await session.start()
    assert transport.connect_calls == 1

    await session.stop(force=True)
    assert session._closed
    assert transport.disconnect_calls == 2
    assert not transport.connected


async def test_a_failed_start_ends_the_phone_call() -> None:
    """The phone provider may have connected the caller already."""
    calls: list[str] = []

    class Phone(SessionActionExecutor):
        async def leave_call(self, session: Session) -> None:
            calls.append(f"hang up, connected={session.transport.connected}")

    class BrokenTransport(_Transport):
        async def warmup(self) -> None:
            raise OSError("transport warmup failed")

    session = Session(_full_config(transport=BrokenTransport(), action_executors=[Phone()]))

    with pytest.raises(OSError, match="transport warmup failed"):
        await session.start()

    assert calls == ["hang up, connected=True"]


# ── A stop while the session starts ──────────────────────────────


@pytest.mark.parametrize("stubborn", [False, True])
async def test_a_forced_stop_does_not_wait_for_the_connection(stubborn: bool) -> None:
    """A transport may ignore the cancellation and connect after the session has stopped."""

    class SlowTransport(_Transport):
        connecting = Gate()

        async def connect(self) -> None:
            with contextlib.suppress(asyncio.CancelledError if stubborn else ()):
                await self.connecting.wait()
            await self.connecting.wait()
            await super().connect()

    transport = SlowTransport()
    session = Session(_full_config(transport=transport))
    starting = asyncio.create_task(session.start())
    await asyncio.wait_for(transport.connecting.reached.wait(), timeout=1)

    await asyncio.wait_for(session.stop(force=True), timeout=1)
    assert session._closed
    assert not session.is_running
    assert starting.done() is not stubborn

    transport.connecting.open()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(starting, timeout=1)
    assert transport.connect_calls == (1 if stubborn else 0)
    assert not transport.connected
    assert not session.is_running
    assert session._audio_input.task is None
    assert session._audio_output.task is None
