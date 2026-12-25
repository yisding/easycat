"""What happens when a machine answers a call that the bot placed.

Each test runs a real session. Only the phone line, the speech providers and the
phone company's API are fakes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from easycat import Session
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.errors import EasyConfigError
from easycat.events import (
    CallAnswered,
    CallEnded,
    CallStateChanged,
    Error,
    STTFinal,
    STTPartial,
    TTSEvent,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.telephony import (
    LeaveMessage,
    OutboundCallConfig,
    TelephonyConfig,
    VoicemailDetectionConfig,
    _voicemail_responder,
    emit_call_status,
)
from easycat.telephony.call_state import OutboundCallState, OutboundCallStateMachine
from easycat.telephony.outbound import OutboundCallManager, emit_telnyx_call_event
from easycat.telephony.voicemail import _LAST_WORDS_TIMEOUT_S
from easycat.timeouts import TimeoutConfig
from easycat.transports.twilio import TwilioConnectionTransport
from tests._fakes import FakeSTT, FakeTransport, FakeTTS
from tests._sessions import make_session
from tests.telephony._twilio_socket import CALL_START, TwilioSocket

CALL = "CA1"
OUTBOUND = {"Direction": "outbound-api"}
MESSAGE = "Hi, this is the clinic. Please call us back."
SOUND = AudioChunk(data=b"\x00\x01" * 320, format=PCM16_MONO_16K)
SCREENING_PROMPT = (
    "Hi, the person you're calling is using a screening service from Google. "
    "Please say your name and why you're calling."
)
GREETING = "You have reached Sam. Please leave a message after the tone."


class PhoneLine(FakeTransport):
    """A call that stays open, on which a test can say something."""

    def __init__(self) -> None:
        super().__init__()
        self.heard: asyncio.Queue[AudioChunk | None] = asyncio.Queue()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        while (chunk := await self.heard.get()) is not None:
            yield chunk

    async def disconnect(self) -> None:
        await super().disconnect()
        self.heard.put_nowait(None)


def speech(text: str) -> AudioChunk:
    """Sound that a test can tell from the sound of another text."""
    return AudioChunk(data=bytes([len(text)]) * 640, format=PCM16_MONO_16K)


class SlowTTS(FakeTTS):
    """Takes a while to speak, so that something can happen in the middle."""

    async def synthesize(self, payload: Any) -> AsyncIterator[TTSEvent]:
        text = payload if isinstance(payload, str) else payload.text
        self.synthesized_texts.append(text)
        for _ in range(10):
            yield TTSEvent(type=TTSEventType.AUDIO, audio=speech(text))
            await asyncio.sleep(0.02)


class FastTTS(FakeTTS):
    """Makes half a second of speech at once, as a real service does."""

    async def synthesize(self, payload: Any) -> AsyncIterator[TTSEvent]:
        async for event in super().synthesize(payload):
            sound = AudioChunk(data=bytes(16_000), format=PCM16_MONO_16K)
            yield replace(event, audio=sound)


class SilentTTS(FakeTTS):
    """Never answers."""

    async def synthesize(self, payload: Any) -> AsyncIterator[TTSEvent]:
        await asyncio.Event().wait()
        yield


class StuckTTS(FakeTTS):
    """Starts to speak and never gets any further."""

    async def synthesize(self, payload: Any) -> AsyncIterator[TTSEvent]:
        async for event in super().synthesize(payload):
            yield event
        await asyncio.Event().wait()


class RecordingAgent:
    """Notes what reaches it."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def run(self, text: str) -> str:
        self.asked.append(text)
        return "Good morning!"


class Call:
    """An outbound call that somebody, or something, has just answered."""

    def __init__(self, session: Session, line: PhoneLine, tts: FakeTTS, agent: Any) -> None:
        self.session = session
        self.line = line
        self.agent = agent
        self.said = tts.synthesized_texts

    async def report(self, **form: str) -> None:
        """Deliver a request that Twilio makes to the status callback address."""
        await emit_call_status({"CallSid": CALL, **form}, self.session.event_bus)

    def somebody_speaks(self) -> None:
        """Send the two chunks of audio that make one turn for the fake VAD and STT."""
        for _ in range(2):
            self.line.heard.put_nowait(SOUND)

    def heard_of(self, text: str) -> int:
        """Count the chunks of ``text``, out of 10, that reached the phone line."""
        return sum(chunk.data == speech(text).data for chunk in self.line.sent)

    async def hears(self, text: str) -> None:
        await self.session.event_bus.emit(STTFinal(text=text, track="inbound"))

    @property
    def state(self) -> OutboundCallState:
        machine = self.session.telephony.get(OutboundCallStateMachine)
        assert machine is not None
        return machine.state

    @property
    def is_over(self) -> bool:
        return self.line.disconnected

    async def until(self, condition: Any) -> None:
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.005)

    async def nothing_more_happens(self) -> None:
        await asyncio.sleep(0.15)


@pytest.fixture(autouse=True)
def short_silences(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_voicemail_responder, "_QUIET_LINE_S", 0.3)
    monkeypatch.setattr(_voicemail_responder, "_LAST_WORD_S", 0)


@pytest.fixture
async def answered() -> AsyncIterator[Any]:
    """Join a call that another part of the app placed: ``await answered(on_voicemail=...)``."""
    sessions: list[Session] = []

    async def join(
        *,
        tts: FakeTTS | None = None,
        stt: Any = FakeSTT,
        timeouts: TimeoutConfig | None = None,
        answer: bool = True,
        **outbound: Any,
    ) -> Call:
        line, agent = PhoneLine(), RecordingAgent()
        tts = tts or FakeTTS()
        config = OutboundCallConfig(**outbound)
        session = make_session(
            line,
            agent=agent,
            tts=tts,
            stt=stt,
            timeouts=timeouts or TimeoutConfig(),
            telephony=TelephonyConfig(outbound=config),
        )
        sessions.append(session)
        await session.start()
        if answer:
            await session.event_bus.emit(CallAnswered(call_sid=CALL, direction="outbound"))
        return Call(session, line, tts, agent)

    yield join
    for session in sessions:
        await session.stop(force=True)


async def test_the_default_is_to_hang_up_without_a_word(answered: Any) -> None:
    call = await answered()

    await call.hears(GREETING)

    await call.until(lambda: call.is_over)
    assert call.said == []


@pytest.mark.parametrize("gate", [False, True])
async def test_a_message_waits_for_the_end_of_the_greeting(answered: Any, gate: bool) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE), classification_gate=gate)

    await call.hears(GREETING)
    await call.nothing_more_happens()
    assert call.said == []

    await call.report(AnsweredBy="machine_end_beep")

    await call.until(lambda: call.is_over)
    assert call.said == [MESSAGE]
    assert call.line.sent, "the message has to reach the phone line before the call ends"


async def test_without_a_report_a_quiet_line_ends_the_greeting(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))

    await call.hears(GREETING)
    for _ in range(3):
        await call.nothing_more_happens()
        await call.hears("Our office is open from nine to five.")
        assert call.said == []

    await call.until(lambda: call.is_over)
    assert call.said == [MESSAGE]


async def test_a_machine_that_is_still_speaking_is_heard_out(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))
    await call.session.event_bus.emit(VADStartSpeaking())

    await call.hears(GREETING)
    for _ in range(4):
        await call.nothing_more_happens()
    assert call.said == []

    await call.session.event_bus.emit(VADStopSpeaking())

    await call.until(lambda: call.is_over)
    assert call.said == [MESSAGE]


async def test_a_beep_is_enough_when_the_words_say_nothing(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))

    await call.report(AnsweredBy="machine_end_beep")

    await call.until(lambda: call.said == [MESSAGE])


async def test_the_greeting_does_not_reach_the_agent(
    answered: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Longer than the bot waits before it takes silence for the end of a turn.
    monkeypatch.setattr(_voicemail_responder, "_QUIET_LINE_S", 1.0)
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))
    await call.hears(GREETING)
    await call.nothing_more_happens()

    call.somebody_speaks()
    await call.until(lambda: call.is_over)

    assert call.agent.asked == []
    assert call.said == [MESSAGE]


async def test_a_reply_under_way_is_cut_and_the_message_is_heard(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE), tts=SlowTTS())
    await call.hears("Hello, who is this?")
    call.somebody_speaks()
    await call.until(lambda: call.line.sent)

    await call.report(AnsweredBy="machine_end_beep")
    await call.until(lambda: call.is_over)

    assert call.said == ["Good morning!", MESSAGE]
    assert call.heard_of("Good morning!") < 10
    assert call.heard_of(MESSAGE) == 10


async def test_the_call_lasts_until_the_message_has_been_played(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE), tts=FastTTS())
    await call.report(AnsweredBy="machine_end_beep")
    await call.until(lambda: call.line.sent)

    await asyncio.sleep(0.4)
    assert not call.is_over

    await call.until(lambda: call.is_over)


async def test_the_message_is_played_on_a_twilio_stream() -> None:
    phone = TwilioSocket()
    phone.push(CALL_START | {"start": CALL_START["start"] | {"customParameters": OUTBOUND}})
    session = make_session(
        TwilioConnectionTransport(phone),  # type: ignore[arg-type]
        tts=FastTTS(),
        telephony=TelephonyConfig(outbound=OutboundCallConfig(on_voicemail=LeaveMessage(MESSAGE))),
    )
    async with session:
        machine = session.telephony.get(OutboundCallStateMachine)
        assert machine is not None
        async with asyncio.timeout(5):
            while machine.state is not OutboundCallState.CLASSIFYING:
                await asyncio.sleep(0.005)
            await emit_call_status(
                {"CallSid": CALL, "AnsweredBy": "machine_end_beep"}, session.event_bus
            )
            while not phone.closed:
                await asyncio.sleep(0.005)

    half_a_second_at_8_khz = 8_000
    assert len(phone.media_pcm()) == half_a_second_at_8_khz


async def test_noise_on_the_line_does_not_cut_the_message(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE), tts=SlowTTS())
    await call.report(AnsweredBy="machine_end_beep")
    await call.until(lambda: call.line.sent)

    call.somebody_speaks()
    await call.until(lambda: call.is_over)

    assert call.said == [MESSAGE]
    assert call.heard_of(MESSAGE) == 10


async def test_a_person_who_answers_gets_the_agent(answered: Any) -> None:
    call = await answered()
    await call.hears("Hello, who is this?")
    assert call.state is OutboundCallState.HUMAN

    call.somebody_speaks()

    await call.until(lambda: call.said == ["Good morning!"])
    assert not call.is_over


async def test_a_person_who_picks_up_during_the_greeting_gets_the_agent(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE), voicemail_pickup_window_s=10)
    await call.hears(GREETING)
    assert call.session.agent_on_hold

    machine = call.session.telephony.get(OutboundCallStateMachine)
    await machine.transition(OutboundCallState.HUMAN)
    await asyncio.sleep(0.5)

    assert not call.session.agent_on_hold
    assert not call.is_over
    assert call.said == []


async def test_a_beep_after_a_person_was_assumed_still_leaves_the_message(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))
    await call.hears("Hello, who is this?")
    assert call.state is OutboundCallState.HUMAN

    await call.report(AnsweredBy="machine_end_beep")

    await call.until(lambda: call.is_over)
    assert call.said == [MESSAGE]


async def test_twilio_taking_a_person_for_a_machine_does_not_hang_up(answered: Any) -> None:
    call = await answered()
    await call.hears("Hello, who is this?")

    await call.report(AnsweredBy="machine_end_silence")
    await call.nothing_more_happens()

    assert call.state is OutboundCallState.HUMAN
    assert not call.is_over


async def test_an_app_can_decide_for_itself(answered: Any) -> None:
    call = await answered(on_voicemail=None)

    await call.hears(GREETING)
    await call.nothing_more_happens()

    assert call.state is OutboundCallState.VOICEMAIL
    assert not call.is_over
    assert not call.session.agent_on_hold


async def test_the_other_side_hanging_up_calls_the_message_off(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))
    await call.hears(GREETING)

    await call.session.event_bus.emit(CallEnded(call_sid=CALL, direction="outbound"))
    await asyncio.sleep(0.5)

    assert call.said == []


async def test_a_message_that_cannot_be_spoken_still_ends_the_call(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))

    async def broken(_text: str) -> None:
        raise RuntimeError("no voice")

    call.session.synthesize_bypass = broken
    await call.hears(GREETING)

    await call.until(lambda: call.is_over)


async def test_stopping_the_session_calls_the_message_off(answered: Any) -> None:
    call = await answered(on_voicemail=LeaveMessage(MESSAGE))
    await call.hears(GREETING)

    await call.session.stop(force=True)
    await asyncio.sleep(0.5)

    assert call.said == []
    assert not [task for task in asyncio.all_tasks() if task.get_name() == "voicemail"]


async def test_a_call_ends_at_its_maximum_length(answered: Any) -> None:
    call = await answered(max_call_duration_s=0.2)
    await call.hears("Hello, who is this?")
    assert not call.is_over

    await call.until(lambda: call.is_over)


async def test_an_incoming_call_is_never_taken_for_a_machine() -> None:
    session = make_session(PhoneLine(), telephony=TelephonyConfig(outbound=OutboundCallConfig()))
    async with session:
        await session.event_bus.emit(CallAnswered(call_sid="CA2", direction="inbound"))
        incoming = Call(session, session.transport, FakeTTS(), None)
        await incoming.hears(GREETING)
        await incoming.nothing_more_happens()

        assert incoming.state is OutboundCallState.INITIATING
        assert not incoming.is_over


# ── Calls that this session placed itself ────────────────────────


class PhoneCompany:
    """Stands in for the Twilio client: creates calls, and notes which ones it ended."""

    def __init__(self) -> None:
        self.dialled: dict[str, Any] = {}
        self.ended: list[tuple[str, str]] = []
        self.refuses = False
        self.calls = self

    def create(self, **kwargs: Any) -> SimpleNamespace:
        self.dialled = kwargs
        return SimpleNamespace(sid=CALL)

    def __call__(self, sid: str) -> SimpleNamespace:
        def update(*, status: str) -> None:
            if self.refuses:
                raise RuntimeError("503")
            self.ended.append((sid, status))

        return SimpleNamespace(update=update)


@pytest.mark.parametrize("refuses", [False, True])
async def test_a_call_that_the_session_placed_is_ended_at_the_phone_company(
    refuses: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    company = PhoneCompany()
    monkeypatch.setattr(
        "easycat.telephony.outbound.TwilioRestOutboundClient", lambda *_args: company
    )
    line = PhoneLine()
    config = OutboundCallConfig(
        from_number="+15550001111",
        twilio_account_sid="AC1",
        twilio_auth_token="token",
        twiml_url="https://bot.example/twiml",
        status_callback_url="https://bot.example/status",
    )
    session = make_session(line, telephony=TelephonyConfig(outbound=config))
    async with session:
        manager = session.telephony.get(OutboundCallManager)
        assert manager is not None
        await manager.place_call("+15552223333")
        assert company.dialled["async_amd_status_callback"] == "https://bot.example/status"
        company.refuses = refuses

        call = Call(session, line, FakeTTS(), None)
        await session.event_bus.emit(CallAnswered(call_sid=CALL, direction="outbound"))
        await call.report(AnsweredBy="machine_end_beep")

        if refuses:
            await call.until(lambda: call.is_over)
        else:
            await call.until(lambda: company.ended == [(CALL, "completed")])


# ── What the phone companies report ──────────────────────────────


@pytest.mark.parametrize(
    ("event_type", "result", "expected"),
    [
        ("call.machine.detection.ended", "machine", ("machine", "", False)),
        ("call.machine.detection.ended", "human", ("human", "detector", False)),
        ("call.machine.detection.ended", "not_sure", ("unknown", "detector", False)),
        ("call.machine.greeting.ended", "ended", ("machine", "", True)),
        ("call.machine.greeting.ended", "beep_detected", ("machine", "detector", True)),
        ("call.machine.premium.greeting.ended", "no_beep_detected", ("machine", "", True)),
        ("call.machine.premium.greeting.ended", "prompt_ended", None),
    ],
)
async def test_telnyx_reports(event_type: str, result: str, expected: Any) -> None:
    from easycat.events import EventBus

    payload = {"call_control_id": "v3:1", "result": result}
    event: Any = await emit_telnyx_call_event(
        {"event_type": event_type, "payload": payload}, EventBus()
    )

    seen = event and (event.result, event.source, event.greeting_ended)
    assert seen == expected


def test_telnyx_listens_to_a_long_greeting_until_its_end() -> None:
    from easycat.telephony.outbound_clients import telnyx_dial_payload_from_create_kwargs

    dial = telnyx_dial_payload_from_create_kwargs(
        {
            "to": "+1555",
            "from_": "+1666",
            "machine_detection": "DetectMessageEnd",
            "machine_detection_timeout": 30,
        },
        connection_id="c1",
        stream_url="wss://media.example",
    )

    assert dial["answering_machine_detection"] == "greeting_end"
    config = dial["answering_machine_detection_config"]
    assert config == {"greeting_total_analysis_time_millis": 30_000}


async def test_a_phone_that_asks_who_is_calling_is_not_a_machine(answered: Any) -> None:
    call = await answered()
    await call.session.event_bus.emit(STTPartial(text=SCREENING_PROMPT, track="inbound"))
    await call.until(lambda: call.state is OutboundCallState.SCREENING)

    await call.report(AnsweredBy="machine_end_silence")
    await asyncio.sleep(2 * _LAST_WORDS_TIMEOUT_S)
    assert call.state is OutboundCallState.SCREENING

    await call.hears("Hello?")
    assert call.state is OutboundCallState.HUMAN
    assert not call.is_over


async def test_a_long_greeting_is_still_recognized_when_the_agent_has_begun(
    answered: Any,
) -> None:
    config = VoicemailDetectionConfig(detection_timeout_s=1)
    call = await answered(voicemail_detection=config)
    await call.until(lambda: call.state is OutboundCallState.UNKNOWN)

    await call.report(AnsweredBy="machine_end_beep")

    await call.until(lambda: call.is_over)


async def test_a_beep_that_is_reported_before_the_call_starts(answered: Any) -> None:
    call = await answered(answer=False)
    await call.report(AnsweredBy="machine_end_beep")

    await call.session.event_bus.emit(CallAnswered(call_sid=CALL, direction="outbound"))

    await call.until(lambda: call.is_over)


async def test_an_app_can_stop_the_session_when_the_message_cannot_be_spoken(
    answered: Any,
) -> None:
    call = await answered(
        on_voicemail=LeaveMessage(MESSAGE),
        tts=SilentTTS(),
        timeouts=TimeoutConfig(tts_first_byte_timeout=0.1),
    )
    stopped: list[bool] = []

    async def stop(_error: Error) -> None:
        await call.session.stop()
        stopped.append(True)

    call.session.on(Error, stop)
    await call.report(AnsweredBy="machine_end_beep")

    await call.until(lambda: stopped)
    assert call.is_over


async def test_a_message_that_never_ends_is_cut_off(
    answered: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_voicemail_responder, "_LONGEST_MESSAGE_S", 0.2)
    call = await answered(on_voicemail=LeaveMessage(MESSAGE), tts=StuckTTS())

    await call.report(AnsweredBy="machine_end_beep")

    await call.until(lambda: call.is_over)


async def test_a_person_who_picks_up_does_not_hear_the_rest_of_the_message(answered: Any) -> None:
    call = await answered(
        on_voicemail=LeaveMessage(MESSAGE), tts=SlowTTS(), voicemail_pickup_window_s=30
    )
    await call.report(AnsweredBy="machine_end_beep")
    await call.until(lambda: call.line.sent)
    cleared = call.line.clear_calls

    await call.hears("Hello? Who is this?")

    assert call.state is OutboundCallState.HUMAN
    assert call.line.clear_calls == cleared + 1
    await call.nothing_more_happens()
    assert call.heard_of(MESSAGE) < 10

    call.somebody_speaks()
    await call.until(lambda: call.said == [MESSAGE, "Good morning!"])
    await asyncio.sleep(2 * _LAST_WORDS_TIMEOUT_S)
    assert call.state is OutboundCallState.HUMAN, "the beep must not count a second time"


@pytest.mark.parametrize("on_voicemail", ["hang_up", LeaveMessage(MESSAGE)])
async def test_an_app_can_save_the_result_before_the_call_ends(
    answered: Any, on_voicemail: Any
) -> None:
    call = await answered(on_voicemail=on_voicemail, stt=lambda: FakeSTT(GREETING))
    saved: list[OutboundCallState] = []

    async def save(change: CallStateChanged) -> None:
        await asyncio.sleep(0.1)
        saved.append(change.new)

    call.session.on(CallStateChanged, save)
    call.somebody_speaks()

    await call.until(lambda: call.is_over)
    assert OutboundCallState.VOICEMAIL in saved


async def test_the_journal_says_why_the_call_ended(answered: Any) -> None:
    call = await answered()

    await call.report(AnsweredBy="machine_end_beep")
    await call.until(lambda: call.is_over)

    assert '"voicemail"' in json.dumps(
        [record.data for record in call.session.journal.read()], default=str
    )


async def test_a_call_that_comes_in_is_not_cut_off_when_it_is_reported_twice(
    answered: Any,
) -> None:
    call = await answered(answer=False, max_call_duration_s=1)
    await call.session.event_bus.emit(CallAnswered(call_sid=CALL, direction="inbound"))

    envelope = {"event_type": "call.answered", "payload": {"call_control_id": CALL}}
    await emit_telnyx_call_event(envelope, call.session.event_bus)

    assert call.state is OutboundCallState.INITIATING
    await asyncio.sleep(1.2)
    assert not call.is_over


async def test_a_call_that_seems_to_come_in_is_explained(
    answered: Any, caplog: pytest.LogCaptureFixture
) -> None:
    call = await answered(answer=False)
    await call.session.event_bus.emit(CallAnswered(call_sid=CALL, direction="inbound"))

    await call.report(AnsweredBy="machine_end_beep")

    assert "twilio_stream_parameters_from_form" in caplog.text


@pytest.mark.parametrize("wrong", ["leave_message", "", 5, "Hi, please call back."])
def test_a_wrong_setting_is_refused(wrong: Any) -> None:
    with pytest.raises(EasyConfigError, match="on_voicemail"):
        OutboundCallConfig(from_number="+15550001111", on_voicemail=wrong)


def test_an_empty_message_is_refused() -> None:
    with pytest.raises(EasyConfigError, match="text to speak"):
        LeaveMessage("  ")
