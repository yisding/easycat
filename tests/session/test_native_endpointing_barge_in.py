"""The VAD's one job when the STT ends the turns: notice the caller interrupting.

A native-endpointing STT (Deepgram Flux, Cartesia ink-2, ElevenLabs realtime)
decides when a turn is over. EasyCat's VAD must then interrupt a busy bot and
change nothing else, or the two would end the same turn twice.

The microphone here is a script: each frame's sample value says what the fake
VAD and STT make of it, and ``_Mic.say`` returns once the session has processed
every frame. No assertion depends on elapsed time.
"""

from __future__ import annotations

import asyncio
from array import array
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from typing import Any, Self

import pytest

from easycat import EasyConfig, create_session
from easycat.audio_format import PCM16_MONO_16K, AudioChunk
from easycat.events import (
    AgentFinal,
    AudioOut,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    CallAnswered,
    Interruption,
    STTEvent,
    STTEventType,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.session._session import Session
from easycat.session._types import SessionConfig
from easycat.session.actions import SessionActions
from easycat.stt.factory import _CATALOG, register_stt_provider
from easycat.stubs import ScriptedTransport, ScriptedTTS
from easycat.turn_manager import TurnManagerState
from easycat.vad import VADConfig
from tests.integration.harness import EventCollector

#: Only bounds a hang; no test waits this long to pass.
_TIMEOUT_S = 20.0


def _frame(level: int) -> AudioChunk:
    return AudioChunk(data=array("h", [level] * 320).tobytes(), format=PCM16_MONO_16K)


#: Loud enough for the energy check, but the VAD does not take it for speech.
NOISE = _frame(5000)
#: Speech the VAD has not confirmed yet, then the frame on which it does.
ONSET = _frame(6000)
CONFIRMED = _frame(7000)
#: The VAD hears silence.
PAUSE = _frame(1)
#: The STT decides that the caller's turn is over.
END_OF_TURN = _frame(8000)


class _Mic(ScriptedTransport):
    def __init__(self) -> None:
        super().__init__(1)
        self.clear_calls = 0
        self._frames: asyncio.Queue[AudioChunk] = asyncio.Queue()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        while True:
            frame = await self._frames.get()
            yield frame
            # Reached only once the session asks for the next frame.
            self._frames.task_done()

    async def say(self, *frames: AudioChunk) -> None:
        for frame in frames:
            self._frames.put_nowait(frame)
        async with asyncio.timeout(_TIMEOUT_S):
            await self._frames.join()

    async def clear_audio(self) -> None:
        self.clear_calls += 1


class _VAD:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls = 0
        self.closed = False
        self._error = error

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Any]:
        self.calls += 1
        if self._error is not None:
            raise self._error
        if chunk.data == CONFIRMED.data:
            yield VADStartSpeaking()
        elif chunk.data == PAUSE.data:
            yield VADStopSpeaking()

    def configure(self, **_settings: Any) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _NativeSTT:
    """Ends a turn itself, and records the frames each stream received."""

    def __init__(self, _config: Any = None) -> None:
        self.streams: list[list[bytes]] = []
        self.commits = 0
        self._events: asyncio.Queue[STTEvent | None] = asyncio.Queue()

    async def start_stream(self) -> None:
        self.streams.append([])
        self._events = asyncio.Queue()

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.streams[-1].append(chunk.data)
        if chunk.data == END_OF_TURN.data:
            text = f"turn {len(self.streams)}"
            await self._events.put(STTEvent(type=STTEventType.FINAL, text=text, ends_turn=True))

    async def commit_segment(self) -> bool:
        self.commits += 1
        return False

    async def end_stream(self) -> None:
        await self._events.put(None)

    async def events(self) -> AsyncIterator[STTEvent]:
        events = self._events
        while (event := await events.get()) is not None:
            yield event


class _LongReplyTTS(ScriptedTTS):
    """Speaks until the test calls ``finish`` or the session cancels it."""

    def __init__(self) -> None:
        super().__init__(1)
        self._release = asyncio.Event()

    def finish(self) -> None:
        self._release.set()

    async def cancel(self) -> None:
        self._release.set()

    async def synthesize(self, payload: Any) -> AsyncIterator[Any]:
        self._release = asyncio.Event()
        async for event in super().synthesize(payload):
            yield event
        await self._release.wait()


class _Agent:
    def __init__(self, on_run: Callable[[], None] = lambda: None) -> None:
        self.thinking = asyncio.Event()
        self.may_answer = asyncio.Event()
        self.may_answer.set()
        self._on_run = on_run

    async def run(self, text: str) -> str:
        self.thinking.set()
        self._on_run()
        await self.may_answer.wait()
        return f"reply to {text}"


@dataclass
class _NativeSTTConfig:
    model: str | None = None


@pytest.fixture
def native_stt_registered() -> Iterator[None]:
    """Register the fake as a native-endpointing provider, then restore the catalog."""
    saved = {
        name: dict(getattr(_CATALOG, name))
        for name in (
            "providers",
            "env_vars",
            "extras",
            "api_domains",
            "probe_modules",
            "capabilities",
            "capability_resolvers",
            "config_to_provider",
        )
    }
    register_stt_provider(
        "native-fake",
        _NativeSTT,
        _NativeSTTConfig,
        capabilities=frozenset({"native_endpointing"}),
    )
    yield
    for name, entries in saved.items():
        table = getattr(_CATALOG, name)
        table.clear()
        table.update(entries)


class _Call:
    """One running session plus the scripted ends it is connected to."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.mic: Any = session.transport
        self.stt: Any = session.stt
        self.events = EventCollector(session.event_bus)
        self.events.subscribe(
            TurnStarted,
            TurnEnded,
            AgentFinal,
            AudioOut,
            BotStartedSpeaking,
            BotStoppedSpeaking,
            Interruption,
            VADStartSpeaking,
            VADStopSpeaking,
        )

    @property
    def state(self) -> TurnManagerState:
        return self.session._turn_manager.state

    def count(self, event_type: type[Any]) -> int:
        return sum(isinstance(event, event_type) for event in self.events.events)

    async def wait_for(self, event_type: type[Any], **options: Any) -> Any:
        return await self.events.wait_for(event_type, timeout=_TIMEOUT_S, **options)

    async def reach_bot_speaking(self) -> None:
        # Two loud frames start a turn from IDLE; the STT then ends it.
        await self.mic.say(NOISE, NOISE, END_OF_TURN)
        await self.wait_for(BotStartedSpeaking)
        assert self.state is TurnManagerState.BOT_SPEAKING

    async def __aenter__(self) -> Self:
        await self.session.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.session.stop(force=True)


@pytest.fixture
def start_call(native_stt_registered: None) -> Callable[..., _Call]:
    def start(*, vad: Any = None, agent: Any = None, tts: Any = None, **overrides: Any) -> _Call:
        session = create_session(
            EasyConfig(
                stt=_NativeSTTConfig(),
                tts=tts or _LongReplyTTS(),
                vad=vad or _VAD(),
                agent=agent or _Agent(),
                transport=_Mic(),
                enable_echo_cancellation=False,
                **{"debug": "off", **overrides},
            )
        )
        assert session._auto_turn_from_stt_final is True
        return _Call(session)

    return start


async def test_speech_over_the_bot_interrupts_it_and_the_next_turn_completes(
    start_call, tmp_path
) -> None:
    async with start_call(debug="light", data_dir=tmp_path) as call:
        await call.reach_bot_speaking()

        await call.mic.say(ONSET, CONFIRMED)

        assert call.count(Interruption) == 1
        assert call.mic.clear_calls >= 1
        assert call.state is TurnManagerState.USER_SPEAKING

        await call.mic.say(ONSET, PAUSE, END_OF_TURN)
        await call.wait_for(AgentFinal, predicate=lambda event: "turn 2" in event.text)

        # The words spoken before the VAD confirmed them reached the STT, once.
        assert call.stt.streams[1][-5:] == [
            frame.data for frame in (ONSET, CONFIRMED, ONSET, PAUSE, END_OF_TURN)
        ]
        assert call.count(TurnStarted) == 2
        names = [record.name for record in call.session.journal.read()]

    # Barge-in latency is measured from the VAD start inside the playback window.
    milestones = ("bot_started_speaking", "vad_start_speaking", "interruption")
    assert sorted(milestones, key=names.index) == list(milestones)


async def test_speech_while_the_agent_thinks_replaces_the_turn(start_call) -> None:
    agent = _Agent()
    agent.may_answer.clear()
    async with start_call(agent=agent) as call:
        await call.mic.say(NOISE, NOISE, END_OF_TURN)
        await agent.thinking.wait()
        assert call.state is TurnManagerState.PROCESSING

        await call.mic.say(ONSET, CONFIRMED)
        assert call.state is TurnManagerState.USER_SPEAKING
        assert call.count(TurnStarted) == 2

        agent.may_answer.set()
        await call.mic.say(END_OF_TURN)
        final = await call.wait_for(AgentFinal)
        assert final.text == "reply to turn 2"


async def test_loud_noise_the_vad_rejects_does_not_interrupt(start_call) -> None:
    async with start_call() as call:
        await call.reach_bot_speaking()

        await call.mic.say(*[NOISE] * 50)

        assert call.state is TurnManagerState.BOT_SPEAKING
        assert call.count(Interruption) == 0
        assert call.mic.clear_calls == 0


async def test_a_pause_inside_the_turn_does_not_end_it(start_call) -> None:
    async with start_call() as call:
        await call.mic.say(ONSET, ONSET, CONFIRMED)

        # The state after each stop is the direct evidence: USER_PAUSED would mean
        # that the VAD had opened a silence timer of its own.
        await call.mic.say(PAUSE)
        assert call.state is TurnManagerState.USER_SPEAKING
        await call.mic.say(PAUSE, CONFIRMED, PAUSE)
        assert call.state is TurnManagerState.USER_SPEAKING

        assert call.count(VADStopSpeaking) == 3
        assert call.count(TurnEnded) == 0
        assert call.stt.commits == 0

        await call.mic.say(END_OF_TURN)
        await call.wait_for(AgentFinal)
        assert call.count(TurnStarted) == call.count(TurnEnded) == 1


async def test_a_vad_stop_while_the_bot_speaks_changes_nothing(start_call) -> None:
    async with start_call() as call:
        await call.reach_bot_speaking()

        await call.mic.say(PAUSE)

        assert call.state is TurnManagerState.BOT_SPEAKING
        assert call.count(Interruption) == 0


async def test_speech_confirmed_just_after_the_bot_stops_starts_one_turn(start_call) -> None:
    tts = _LongReplyTTS()
    async with start_call(tts=tts) as call:
        await call.reach_bot_speaking()
        await call.mic.say(ONSET)

        tts.finish()
        await call.wait_for(BotStoppedSpeaking)
        assert call.state is TurnManagerState.IDLE

        # The VAD start does not begin a turn from IDLE; the energy check does,
        # with the onset the caller spoke over the bot still in its pre-roll.
        await call.mic.say(CONFIRMED)
        assert call.state is TurnManagerState.IDLE
        await call.mic.say(ONSET)
        assert call.state is TurnManagerState.USER_SPEAKING
        assert call.count(TurnStarted) == 2
        assert call.count(Interruption) == 0
        assert call.stt.streams[1][-3:] == [frame.data for frame in (ONSET, CONFIRMED, ONSET)]


async def test_a_reply_marked_no_interrupt_still_plays_to_the_end(start_call) -> None:
    actions = SessionActions()
    agent = _Agent(on_run=lambda: actions.end_call(reason="done"))
    async with start_call(agent=agent, session_actions=actions) as call:
        await call.reach_bot_speaking()

        await call.mic.say(ONSET, CONFIRMED)

        assert call.count(VADStartSpeaking) == 1
        assert call.count(Interruption) == 0
        assert call.state is TurnManagerState.BOT_SPEAKING


async def test_a_failing_vad_costs_barge_in_but_not_the_call(start_call, caplog) -> None:
    vad = _VAD(error=RuntimeError("inference failed"))
    async with start_call(vad=vad) as call:
        frames = [NOISE] * 30
        await call.mic.say(*frames, END_OF_TURN)
        await call.wait_for(AgentFinal)

        assert call.session.is_running
        assert call.stt.streams[0] == [frame.data for frame in (*frames, END_OF_TURN)]
        # It is switched off after a run of failures instead of retried forever.
        assert vad.calls == 10
        assert caplog.text.count("can no longer interrupt the bot") == 1


async def test_a_vad_that_fails_to_warm_up_costs_barge_in_but_not_the_call(
    start_call, caplog
) -> None:
    class _ColdVAD(_VAD):
        async def warmup(self) -> None:
            raise RuntimeError("model file is missing")

    vad = _ColdVAD()
    async with start_call(vad=vad) as call:
        await call.reach_bot_speaking()
        await call.mic.say(ONSET, CONFIRMED)

        assert call.state is TurnManagerState.BOT_SPEAKING
        assert vad.calls == 0
        assert caplog.text.count("cannot interrupt the bot") == 1
        assert "model file is missing" in caplog.text


async def test_a_vad_that_ends_turns_must_warm_up() -> None:
    class _ColdVAD(_VAD):
        async def warmup(self) -> None:
            raise RuntimeError("model file is missing")

    session = Session(
        SessionConfig(
            transport=_Mic(), stt=_NativeSTT(), tts=_LongReplyTTS(), vad=_ColdVAD(), agent=_Agent()
        )
    )
    with pytest.raises(RuntimeError, match="model file is missing"):
        await session.start()
    await session.stop(force=True)


async def test_a_session_without_a_vad_backend_runs_without_barge_in(
    start_call, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def missing_backend(_config: Any) -> Any:
        raise RuntimeError("Install Silero VAD with: uv add 'easycat[silero-vad]'")

    monkeypatch.setattr("easycat.config._factory.create_vad", missing_backend)

    async with start_call(vad=VADConfig()) as call:
        assert caplog.text.count("cannot interrupt the bot") == 1
        await call.reach_bot_speaking()
        await call.mic.say(ONSET, CONFIRMED)
        assert call.state is TurnManagerState.BOT_SPEAKING


async def test_without_a_vad_the_caller_is_heard_as_soon_as_the_reply_is_sent(
    start_call, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_backend(_config: Any) -> Any:
        raise RuntimeError("Install Silero VAD with: uv add 'easycat[silero-vad]'")

    monkeypatch.setattr("easycat.config._factory.create_vad", missing_backend)
    minute_of_audio = AudioChunk(data=bytes(60 * 32_000), format=PCM16_MONO_16K)

    async with start_call(vad=VADConfig(), tts=ScriptedTTS([minute_of_audio])) as call:
        await call.mic.say(NOISE, NOISE, END_OF_TURN)
        await call.wait_for(BotStoppedSpeaking)

        # Most of the reply is still playing, but only a new turn can hear them.
        await call.mic.say(NOISE, NOISE, END_OF_TURN)
        await call.wait_for(AgentFinal, predicate=lambda event: "turn 2" in event.text)


@pytest.mark.parametrize("frames", [1, 30], ids=["short reply", "long reply"])
async def test_without_a_vad_the_last_playback_mark_covers_the_whole_reply(frames: int) -> None:
    class _MarkingMic(_Mic):
        """Notes how much of the reply each playback mark follows."""

        def __init__(self) -> None:
            super().__init__()
            self.frames_at_mark: list[int] = []

        async def send_playback_mark(self, name: str | None = None) -> str:
            self.frames_at_mark.append(len(self.sent))
            return name or "mark"

    session = Session(
        SessionConfig(
            transport=_MarkingMic(),
            stt=_NativeSTT(),
            tts=ScriptedTTS([NOISE] * frames),
            agent=_Agent(),
            enable_vad=False,
            auto_turn_from_stt_final=True,
        )
    )
    async with _Call(session) as call:
        await call.mic.say(NOISE, NOISE, END_OF_TURN)
        await call.wait_for(BotStoppedSpeaking)

        assert len(call.mic.sent) == frames
        assert call.mic.frames_at_mark[-1:] == [frames]


async def test_only_speech_the_vad_confirms_interrupts_the_greeting(start_call) -> None:
    async with start_call(greeting="Welcome to the clinic.") as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await call.wait_for(AudioOut)

        # Loud enough to start a turn, which on its own proves nothing.
        await call.mic.say(NOISE, NOISE)
        assert call.count(TurnStarted) == 1
        assert call.count(Interruption) == 0
        assert call.mic.clear_calls == 0

        await call.mic.say(CONFIRMED)
        assert call.count(Interruption) == 1
        assert call.mic.clear_calls == 1


async def test_a_hand_built_session_config_follows_the_same_rule() -> None:
    vad = _VAD()
    session = Session(
        SessionConfig(
            transport=_Mic(),
            stt=_NativeSTT(),
            tts=_LongReplyTTS(),
            vad=vad,
            agent=_Agent(),
            auto_turn_from_stt_final=True,
        )
    )
    async with _Call(session) as call:
        await call.mic.say(CONFIRMED, ONSET, PAUSE)
        assert call.state is TurnManagerState.USER_SPEAKING

        await call.mic.say(END_OF_TURN)
        await call.wait_for(BotStartedSpeaking)
        await call.mic.say(CONFIRMED)
        assert call.count(Interruption) == 1

    assert vad.closed is True
