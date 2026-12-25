"""Place a call through Telnyx and talk to whoever answers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any

import pytest

pytest.importorskip("aiohttp")

from easycat import Session, TelephonyConfig
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import CallAnswered, STTFinal
from easycat.session.actions import TransferCallAction
from easycat.telephony import LeaveMessage, OutboundCallConfig
from easycat.telephony.outbound import OutboundCallManager, emit_telnyx_call_event
from easycat.telephony.stream_tokens import StreamTokenContext, StreamTokenStore
from easycat.transports import TelnyxTransport, TelnyxTransportConfig
from tests._fakes import FakeTTS
from tests._sessions import make_session
from tests.telephony._fake_telnyx import CALL, THEM, US, FakeTelnyx, report

pytestmark = pytest.mark.integration_socket

GREETING = "Hello, this is the clinic."
MESSAGE = "Hi, this is the clinic. Please call us back."


class HalfASecond(FakeTTS):
    """Speaks half a second for each text."""

    async def synthesize(self, payload: Any) -> AsyncIterator[Any]:
        async for event in super().synthesize(payload):
            sound = AudioChunk(data=b"\x01\x02" * 8_000, format=PCM16_MONO_16K)
            yield replace(event, audio=sound)


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 - looks at state that has no event
            await asyncio.sleep(0.005)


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
        assert transport._server is not None
        port = next(iter(transport._server.sockets)).getsockname()[1]
        telnyx.media_ports.append(port)  # type: ignore[attr-defined]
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


async def test_a_phone_that_still_rings_stops_when_the_session_does(
    telnyx: FakeTelnyx, dial: Any
) -> None:
    session = await dial()

    await session.stop()

    assert telnyx.commands == ["hangup"]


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

    await session._execute_session_action(TransferCallAction(target="+15559990000"))
    await session.stop()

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
