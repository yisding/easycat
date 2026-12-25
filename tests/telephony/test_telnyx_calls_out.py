"""Place a call through Telnyx and talk to whoever answers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiohttp")

from easycat import Session, TelephonyConfig
from easycat.events import CallAnswered, CallEnded, CallFailed, STTFinal
from easycat.session.actions import TransferCallAction
from easycat.telephony import LeaveMessage, OutboundCallConfig
from easycat.telephony.outbound import OutboundCallManager, emit_telnyx_call_event
from easycat.telephony.session_actions import TelnyxSessionActionConfig
from easycat.telephony.stream_tokens import StreamTokenContext, StreamTokenStore
from easycat.transports import TelnyxTransport, TelnyxTransportConfig
from tests._sessions import EchoAgent, make_app, make_session
from tests.telephony._fake_telnyx import CALL, THEM, US, FakeTelnyx, HalfASecond, report

pytestmark = pytest.mark.integration_socket

GREETING = "Hello, this is the clinic."
MESSAGE = "Hi, this is the clinic. Please call us back."


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


def port_of(transport: TelnyxTransport) -> int:
    assert transport._server is not None
    return next(iter(transport._server.sockets)).getsockname()[1]


@pytest.fixture
async def telnyx(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeTelnyx]:
    ports: list[int] = []
    async with FakeTelnyx(media_port=lambda: ports[0]) as telnyx:
        telnyx.media_ports = ports  # type: ignore[attr-defined]
        monkeypatch.setattr("easycat.telephony.telnyx_client.TELNYX_API_BASE_URL", telnyx.api_url)
        yield telnyx


@pytest.fixture
async def dial(telnyx: FakeTelnyx) -> AsyncIterator[Any]:
    """Start a session that calls somebody: ``session = await dial()``."""
    sessions: list[Session] = []

    async def place(*, on_voicemail: Any = "hang_up", **app: Any) -> Session:
        tokens = StreamTokenStore()
        transport = TelnyxTransport(
            TelnyxTransportConfig(port=0, stream_token_validator=tokens.consume_start)
        )
        session = make_session(
            transport,
            tts=HalfASecond(),
            telephony=TelephonyConfig(
                outbound=OutboundCallConfig(
                    provider="telnyx",
                    from_number=US,
                    telnyx_api_key="KEY",
                    telnyx_connection_id="connection-1",
                    telnyx_stream_url=lambda: tokens.sign_url("wss://voice.example.com"),
                    telnyx_webhook_url="https://voice.example.com/status",
                    on_voicemail=on_voicemail,
                )
            ),
            **app,
        )
        sessions.append(session)
        await session.start()
        telnyx.media_ports.append(port_of(transport))  # type: ignore[attr-defined]
        manager = session.telephony.get(OutboundCallManager)
        assert manager is not None
        assert await manager.place_call(THEM) == CALL
        return session

    yield place
    for session in sessions:
        await session.stop(force=True)


async def test_the_person_who_answers_hears_the_bot(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial(greeting=GREETING)
    answered: list[CallAnswered] = []
    session.event_bus.subscribe(CallAnswered, answered.append)

    await telnyx.person_answers()
    await until(lambda: telnyx.heard)

    assert telnyx.dialled["to"] == THEM
    assert telnyx.dialled["from"] == US
    assert telnyx.dialled["connection_id"] == "connection-1"
    assert telnyx.dialled["webhook_url"] == "https://voice.example.com/status"
    # Telnyx ends the call then, also when this program no longer runs.
    assert telnyx.dialled["time_limit_secs"] == 360
    # The stream token is good for one connection.
    assert telnyx.dialled["enable_reconnect"] is False
    assert [(event.call_sid, event.direction) for event in answered] == [(CALL, "outbound")]
    assert session.tts.synthesized_texts == [GREETING]


async def test_the_greeting_waits_for_the_sound(telnyx: FakeTelnyx, dial: Any) -> None:
    """Telnyx can report the answer before it opens the audio stream."""
    session = await dial(greeting=GREETING)

    await emit_telnyx_call_event(report("call.answered"), session.event_bus)
    await asyncio.sleep(0.05)
    await telnyx.person_answers()

    await until(lambda: telnyx.heard)
    assert session.tts.synthesized_texts == [GREETING]


async def test_a_message_is_left_on_an_answering_machine(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial(on_voicemail=LeaveMessage(MESSAGE))
    await telnyx.person_answers()
    await until(lambda: session.transport.call_control_id)

    await emit_telnyx_call_event(
        report("call.machine.detection.ended", result="machine"), session.event_bus
    )
    await emit_telnyx_call_event(
        report("call.machine.greeting.ended", result="beep_detected"), session.event_bus
    )
    await until(lambda: telnyx.call_is_over)

    assert telnyx.dialled["answering_machine_detection"] == "greeting_end"
    assert session.tts.synthesized_texts == [MESSAGE]
    assert len(telnyx.heard) == 16_000, "the whole message has to be heard"
    assert telnyx.commands == ["hangup"]


async def test_the_call_ends_when_the_session_does(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial()
    await telnyx.person_answers()
    await session.event_bus.emit(STTFinal(text="Hello, who is this?", track="inbound"))

    await session.stop()

    assert telnyx.commands == ["hangup"]


async def test_stop_waits_for_a_hang_up_that_has_begun(telnyx: FakeTelnyx, dial: Any) -> None:
    telnyx.answers_a_command_after_s = 0.2
    session = await dial()
    await telnyx.person_answers()
    await until(lambda: session.transport.call_control_id)
    await emit_telnyx_call_event(
        report("call.machine.greeting.ended", result="beep_detected"), session.event_bus
    )
    await until(lambda: telnyx.call_is_over)

    await session.stop()

    manager = session.telephony.get(OutboundCallManager)
    assert manager is not None
    assert not manager.owns_call(CALL)


async def test_a_phone_that_still_rings_stops_when_the_session_does(
    telnyx: FakeTelnyx, dial: Any
) -> None:
    session = await dial()

    await session.stop()

    assert telnyx.commands == ["hangup"]


async def test_a_call_ends_when_its_audio_cannot_reach_us(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial()

    await emit_telnyx_call_event(
        report("streaming.failed", failure_reason="connection_failed"), session.event_bus
    )

    assert telnyx.commands == ["hangup"]


async def test_the_bot_can_end_a_call_that_still_rings(
    telnyx: FakeTelnyx, dial: Any, caplog: pytest.LogCaptureFixture
) -> None:
    session = await dial()

    await session.end_call()

    await until(lambda: telnyx.call_is_over)
    assert "failed" not in caplog.text


async def test_stop_waits_for_a_call_that_is_being_placed(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial()
    manager = session.telephony.get(OutboundCallManager)
    assert manager is not None
    await emit_telnyx_call_event(
        report("call.hangup", hangup_cause="user_busy"), session.event_bus
    )
    telnyx.answers_a_dial_after_s = 0.1
    calling = asyncio.create_task(manager.place_call(THEM))
    await asyncio.sleep(0.05)

    await session.stop()

    assert telnyx.commands == ["hangup"]
    with pytest.raises(RuntimeError, match="invalidated"):
        await calling


async def test_the_next_call_can_follow_one_that_nobody_answered(
    telnyx: FakeTelnyx, dial: Any
) -> None:
    session = await dial()
    manager = session.telephony.get(OutboundCallManager)
    assert manager is not None
    await emit_telnyx_call_event(
        report("call.hangup", hangup_cause="no_answer"), session.event_bus
    )

    # The report on its end can be quicker than the answer to our request.
    telnyx.answers_a_dial_after_s = 0.1
    calling = asyncio.create_task(manager.place_call(THEM))
    await asyncio.sleep(0.05)
    await emit_telnyx_call_event(
        report("call.hangup", call_control_id="v3:call-2", hangup_cause="user_busy"),
        session.event_bus,
    )

    assert await calling == "v3:call-2"
    assert await manager.place_call(THEM) == "v3:call-3"


async def test_a_call_that_nobody_reports_on_counts_as_unanswered(
    telnyx: FakeTelnyx, dial: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("easycat.telephony.outbound.LONGEST_RINGING_S", 0.05)
    session = await dial()
    failed: list[CallFailed] = []
    session.event_bus.subscribe(CallFailed, failed.append)

    await until(lambda: failed)

    assert (failed[0].call_sid, failed[0].reason) == (CALL, "no-answer")
    # Somebody may have answered, and wait for a bot that never got the news.
    assert telnyx.commands == ["hangup"]


async def test_a_session_that_is_over_places_no_more_calls(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial()
    await telnyx.person_answers()
    await until(lambda: session.transport.call_control_id)
    await telnyx.person_hangs_up()
    await session.wait_ended()

    with pytest.raises(RuntimeError, match="Start a new one"):
        await session.telephony.get(OutboundCallManager).place_call(THEM)


@pytest.mark.parametrize("event_type", [CallAnswered, CallEnded])
@pytest.mark.parametrize("from_another_task", [False, True])
async def test_an_event_handler_can_stop_the_session(
    telnyx: FakeTelnyx, dial: Any, event_type: type, from_another_task: bool
) -> None:
    """The handler runs inside the connection that stop() closes."""
    session = await dial()

    async def stop(_event: object) -> None:
        if from_another_task:
            await asyncio.create_task(session.stop())
        else:
            await session.stop()

    session.event_bus.subscribe(event_type, stop)
    await telnyx.person_answers()
    if event_type is CallEnded:
        await until(lambda: session.transport.call_control_id)
        await telnyx.person_hangs_up()

    await until(lambda: session._closed)


async def test_the_person_can_hang_up_first(
    telnyx: FakeTelnyx, dial: Any, caplog: pytest.LogCaptureFixture
) -> None:
    session = await dial()
    await telnyx.person_answers()

    await telnyx.person_hangs_up()
    await session.stop()

    assert telnyx.commands == []
    assert "may still be open" not in caplog.text


async def test_a_transferred_call_goes_on(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial()
    await telnyx.person_answers()
    await until(lambda: session.transport.call_control_id)

    await session._action_runner.execute(TransferCallAction(target="+15559990000"))
    await session.stop()

    assert telnyx.commands == ["transfer"]


async def test_a_transfer_that_has_begun_is_not_cut_off(telnyx: FakeTelnyx, dial: Any) -> None:
    telnyx.answers_a_command_after_s = 0.2
    session = await dial()
    await telnyx.person_answers()
    await until(lambda: session.transport.call_control_id)
    action = TransferCallAction(target="+15559990000")
    transferring = asyncio.create_task(session._action_runner.execute(action))
    await until(lambda: telnyx.commands)

    transferring.cancel()  # as a forced stop does with the reply in progress
    await session.stop(force=True)

    assert telnyx.commands == ["transfer"]


async def test_the_stream_token_works_once(telnyx: FakeTelnyx, dial: Any) -> None:
    session = await dial()
    await telnyx.person_answers()
    await until(lambda: session.transport.call_control_id)
    url = telnyx.dialled["stream_url"]
    assert url.startswith("wss://voice.example.com/?EasyCatStreamToken=")

    validator = session.transport._config.stream_token_validator
    token = url.partition("EasyCatStreamToken=")[2]
    assert not validator(
        StreamTokenContext(token=token, call_sid=CALL, stream_sid="stream-2", parameters={})
    )


@pytest.mark.parametrize("somebody_answers", [True, False])
async def test_the_code_in_the_setup_guide_places_a_call(
    telnyx: FakeTelnyx, monkeypatch: pytest.MonkeyPatch, somebody_answers: bool
) -> None:
    if not somebody_answers:
        monkeypatch.setattr("easycat.telephony.outbound.LONGEST_RINGING_S", 0.05)
    guide = (Path(__file__).parents[2] / "docs/reference/telephony.md").read_text()
    [_, code] = guide.split("## Place a call")[1].split("```python\n", 1)
    monkeypatch.setenv("TELNYX_VOICE_FROM", US)
    monkeypatch.setenv("TELNYX_API_KEY", "KEY")
    monkeypatch.setenv("TELNYX_CONNECTION_ID", "connection-1")
    monkeypatch.setenv("TELNYX_STREAM_URL", "wss://voice.example.com")
    lines: list[TelnyxTransport] = []

    def on_a_free_port(config: TelnyxTransportConfig) -> TelnyxTransport:
        lines.append(TelnyxTransport(replace(config, host="127.0.0.1", port=0)))
        return lines[0]

    example: dict[str, Any] = {}
    exec(code.split("```")[0], example)  # noqa: S102 - our own documentation
    example |= {"VoiceApp": make_app, "TelnyxTransport": on_a_free_port}
    calling = asyncio.create_task(example["call"](EchoAgent, THEM))
    await until(lambda: telnyx.dialled)
    telnyx.media_ports.append(port_of(lines[0]))  # type: ignore[attr-defined]

    if somebody_answers:
        await telnyx.person_answers()
        await until(lambda: lines[0].call_control_id)
        assert not calling.done()
        await telnyx.person_hangs_up()

    async with asyncio.timeout(5):
        await calling
    assert telnyx.call_is_over


async def test_a_session_that_cannot_hang_up_says_so(caplog: pytest.LogCaptureFixture) -> None:
    make_session(TelnyxTransport(TelnyxTransportConfig(port=0)))
    assert "telnyx_actions" in caplog.text

    caplog.clear()
    make_session(
        TelnyxTransport(TelnyxTransportConfig(port=0)),
        telephony=TelephonyConfig(telnyx_actions=TelnyxSessionActionConfig(api_key="KEY")),
    )
    assert "telnyx_actions" not in caplog.text
