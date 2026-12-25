"""An outbound call changes between a machine and a person after it was classified."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from easycat.events import (
    CallAnswered,
    CallEnded,
    Event,
    EventBus,
    STTFinal,
    VoicemailDetected,
)
from easycat.telephony.call_state import (
    CallStateChanged,
    OutboundCallState,
    OutboundCallStateMachine,
)

HUMAN = OutboundCallState.HUMAN
VOICEMAIL = OutboundCallState.VOICEMAIL

PERSON = VoicemailDetected(result="human")
MACHINE = VoicemailDetected(result="machine")
FUSED_PERSON = VoicemailDetected(result="human", source="fusion")
FUSED_MACHINE = VoicemailDetected(result="machine", source="fusion")


def heard(text: str, track: str | None = "inbound") -> STTFinal:
    return STTFinal(text=text, track=track)


@asynccontextmanager
async def answered_call(bus: EventBus, **settings: Any) -> AsyncIterator[OutboundCallStateMachine]:
    machine = OutboundCallStateMachine(bus, classification_timeout_s=60, **settings)
    machine.start()
    try:
        await bus.emit(CallAnswered(call_sid="CA1"))
        yield machine
    finally:
        machine.stop()


LATE = {"late_voicemail_window_s": 5.0}
PICKUP = {"voicemail_pickup_window_s": 5.0}
FUSED = {"expect_fused_voicemail": True}


@pytest.mark.parametrize(
    ("settings", "steps"),
    [
        pytest.param(LATE, [(PERSON, HUMAN), (MACHINE, VOICEMAIL)], id="a late beep"),
        pytest.param({}, [(PERSON, HUMAN), (MACHINE, HUMAN)], id="a late beep, no window"),
        pytest.param(
            {**LATE, **FUSED},
            [(FUSED_PERSON, HUMAN), (MACHINE, HUMAN), (FUSED_MACHINE, VOICEMAIL)],
            id="a late beep, only the fused verdict counts",
        ),
        pytest.param(PICKUP, [(MACHINE, VOICEMAIL), (heard("Hello?"), HUMAN)], id="a pickup"),
        pytest.param(
            {}, [(MACHINE, VOICEMAIL), (heard("Hello?"), VOICEMAIL)], id="a pickup, no window"
        ),
        pytest.param(
            PICKUP, [(MACHINE, VOICEMAIL), (FUSED_PERSON, HUMAN)], id="a verdict of a pickup"
        ),
        pytest.param(
            {**PICKUP, **FUSED},
            [(FUSED_MACHINE, VOICEMAIL), (PERSON, VOICEMAIL)],
            id="a pickup, only the fused verdict counts",
        ),
        pytest.param(
            {**LATE, **PICKUP},
            [(PERSON, HUMAN), (MACHINE, VOICEMAIL), (heard("Yeah?"), HUMAN)],
            id="there and back",
        ),
    ],
)
async def test_the_state_after_each_event(
    settings: dict[str, Any], steps: list[tuple[Event, OutboundCallState]]
) -> None:
    bus = EventBus()
    changes: list[OutboundCallState] = []
    async with answered_call(bus, **settings) as machine:
        states = [machine.state]
        bus.subscribe(CallStateChanged, lambda change: changes.append(change.new))
        for event, state in steps:
            await bus.emit(event)
            assert machine.state == state, event
            if state != states[-1]:
                states.append(state)

    assert changes == states[1:]


@pytest.mark.parametrize(
    "text",
    [
        "Please leave a message after the beep",
        "You've reached Sarah.",
        "Sorry, I can't come to the phone.",
        "You\u2019ve reached Sarah.",
        "Sorry, I can\u2019t come to the phone.",
    ],
)
async def test_the_greeting_of_a_machine_is_not_a_pickup(text: str) -> None:
    bus = EventBus()
    async with answered_call(bus, **PICKUP) as machine:
        await bus.emit(MACHINE)
        await bus.emit(heard(text))

        assert machine.state == VOICEMAIL


@pytest.mark.parametrize(
    ("track", "state"),
    [
        ("inbound", HUMAN),
        ("inbound_track", HUMAN),
        ("caller", HUMAN),
        ("INBOUND", HUMAN),
        ("outbound", VOICEMAIL),
        (None, VOICEMAIL),
    ],
)
async def test_only_the_other_side_can_pick_up(
    track: str | None, state: OutboundCallState
) -> None:
    bus = EventBus()
    async with answered_call(bus, **PICKUP) as machine:
        await bus.emit(MACHINE)
        await bus.emit(heard("Hello?", track))

        assert machine.state == state


@pytest.mark.parametrize(
    ("window", "first", "late"),
    [
        ("late_voicemail_window_s", PERSON, MACHINE),
        ("voicemail_pickup_window_s", MACHINE, heard("Hello?")),
    ],
)
async def test_a_window_closes(window: str, first: Event, late: Event) -> None:
    bus = EventBus()
    async with answered_call(bus, **{window: 0.05}) as machine:
        await bus.emit(first)
        state = machine.state
        await asyncio.sleep(0.3)

        await bus.emit(late)

        assert machine.state == state


@pytest.mark.parametrize(
    ("window", "verdict"),
    [("late_voicemail_window", PERSON), ("voicemail_pickup_window", MACHINE)],
)
async def test_the_end_of_the_call_closes_a_window(window: str, verdict: Event) -> None:
    bus = EventBus()
    async with answered_call(bus, **{f"{window}_s": 60.0}) as machine:
        await bus.emit(verdict)
        assert machine._timers.active(window)

        await bus.emit(CallEnded(call_sid="CA1"))

        assert machine.state == OutboundCallState.ENDED
        assert not machine._timers.active(window)


async def test_a_machine_opens_the_gate_and_drops_the_opener() -> None:
    """A message to leave, or the answer to a pickup, would wait forever otherwise."""
    bus = EventBus()
    async with answered_call(bus, classification_gate=True, **PICKUP) as machine:
        assert machine.gate.is_buffering

        await bus.emit(MACHINE)
        assert not machine.gate.is_buffering

        await bus.emit(heard("Hello?"))
        assert machine.state == HUMAN
        assert not machine.gate.is_buffering
