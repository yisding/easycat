"""Find the session of a phone call, and end the calls that have none."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("aiohttp")

from easycat.events import (
    CallAnswered,
    CallEnded,
    CallFailed,
    Event,
    EventBus,
    VoicemailDetected,
)
from easycat.telephony import CallSessionIndex
from easycat.telephony.telnyx_webhooks import transfer_client_state
from tests.telephony._fake_telnyx import CALL, report


class Phone:
    def __init__(self) -> None:
        self.hung_up: list[str] = []

    async def hang_up(self, call_sid: str) -> None:
        self.hung_up.append(call_sid)


@pytest.fixture
def phone() -> Phone:
    return Phone()


@pytest.fixture
def calls(phone: Phone) -> CallSessionIndex:
    return CallSessionIndex(phone.hang_up)


async def test_a_call_that_no_session_takes_ends(phone: Phone, calls: CallSessionIndex) -> None:
    calls.expect(CALL, within_s=0.01)
    assert (CALL in calls, len(calls)) == (True, 1)

    await asyncio.sleep(0.05)

    assert phone.hung_up == [CALL]
    assert (CALL in calls, len(calls)) == (False, 0)


async def test_a_call_that_a_session_takes_goes_on(phone: Phone, calls: CallSessionIndex) -> None:
    session = SimpleNamespace(event_bus=EventBus())
    calls.expect(CALL, within_s=0.01)
    stop_tracking = calls.track(session)
    await session.event_bus.emit(CallAnswered(call_sid=CALL))
    # Telnyx repeats a webhook when it misses our response.
    calls.expect(CALL, within_s=0.01)

    await asyncio.sleep(0.05)
    await calls.close()

    assert phone.hung_up == []
    assert calls.get(CALL) is session
    assert len(calls) == 1
    stop_tracking()
    assert len(calls) == 0


async def test_a_call_is_forgotten_when_it_ends(phone: Phone, calls: CallSessionIndex) -> None:
    session = SimpleNamespace(event_bus=EventBus())
    calls.track(session)
    await session.event_bus.emit(CallAnswered(call_sid=CALL))
    await session.event_bus.emit(CallEnded(call_sid=CALL))
    assert CALL not in calls

    calls.expect(CALL, within_s=0.01)
    await calls.note_telnyx_webhook(report("call.hangup", hangup_cause="no_answer"))

    await asyncio.sleep(0.05)
    assert phone.hung_up == []


async def test_a_report_waits_for_the_session_of_its_call(calls: CallSessionIndex) -> None:
    session = SimpleNamespace(event_bus=EventBus())
    heard: list[Event] = []
    session.event_bus.subscribe(VoicemailDetected, heard.append)
    calls.track(session)
    first, second = (VoicemailDetected(result=result) for result in ("machine", "unknown"))
    calls.expect(CALL, within_s=60)

    await calls.emit(CALL, first)
    calls.expect(CALL, within_s=60)
    await calls.emit(CALL, second)
    await calls.emit("a call that nobody expects", first)
    assert heard == []

    await session.event_bus.emit(CallAnswered(call_sid=CALL))
    await asyncio.sleep(0.01)
    assert heard == [first, second]

    await calls.emit(CALL, first)
    assert heard == [first, second, first]


async def test_close_ends_the_calls_that_still_wait(phone: Phone, calls: CallSessionIndex) -> None:
    calls.expect("call-1", within_s=60)
    calls.expect("call-2", within_s=60)

    await calls.close()

    assert phone.hung_up == ["call-1", "call-2"]


@pytest.mark.parametrize(
    ("webhook", "hung_up"),
    [
        (report("streaming.failed", failure_reason="connection_failed"), [CALL]),
        (
            report(
                "call.hangup",
                call_control_id="the new call",
                client_state=transfer_client_state(CALL),
                hangup_cause="no_answer",
            ),
            [CALL],
        ),
        (
            report(
                "call.hangup",
                call_control_id="the new call",
                client_state=transfer_client_state(CALL),
                hangup_cause="unspecified",
            ),
            [CALL],
        ),
        (
            report(
                "call.hangup",
                call_control_id="the new call",
                client_state=transfer_client_state(CALL),
                hangup_cause="normal_clearing",
            ),
            [],
        ),
        # This also comes after a transfer, when the call goes on with somebody else.
        (report("streaming.stopped"), []),
        (report("call.hangup", hangup_cause="no_answer"), []),
    ],
    ids=[
        "the audio failed",
        "nobody took the transferred call",
        "the transferred call failed for no given reason",
        "the transferred call is over",
        "the audio stopped",
        "nobody answered",
    ],
)
async def test_a_call_with_nobody_on_our_side_ends(
    phone: Phone, calls: CallSessionIndex, webhook: dict[str, object], hung_up: list[str]
) -> None:
    await calls.note_telnyx_webhook(webhook)

    assert phone.hung_up == hung_up


async def test_a_failure_to_hang_up_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    async def fail(_call_sid: str) -> None:
        raise TimeoutError("Telnyx did not answer")

    await CallSessionIndex(fail).end(CALL)

    assert f"Could not end call {CALL}, so it may still be open" in caplog.text


@pytest.mark.parametrize(
    "over",
    [CallEnded(call_sid="CA123"), CallFailed(call_sid="CA123", reason="busy")],
    ids=lambda event: type(event).__name__,
)
async def test_a_session_is_found_while_its_call_runs(
    over: CallEnded | CallFailed,
) -> None:
    bus = EventBus()
    session = SimpleNamespace(event_bus=bus)
    index = CallSessionIndex()  # a server that never hangs up
    cleanup = index.track(session)

    await bus.emit(CallAnswered(call_sid="CA123"))
    assert index.get("CA123") is session
    await bus.emit(over)
    assert index.get("CA123") is None

    cleanup()
    await bus.emit(CallAnswered(call_sid="CA-LATE"))
    assert index.get("CA-LATE") is None
