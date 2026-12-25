"""The bot is speaking until the caller has *heard* the reply.

TTS makes speech faster than it is spoken, so most of a reply sits buffered at
the phone provider or in the browser after synthesis has finished. These tests
use a far end that accepts audio at once and plays it in real time, which is
what those buffers do.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Self

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.cancel import CancelToken
from easycat.events import (
    AudioOut,
    BotStoppedSpeaking,
    CallAnswered,
    CallEnded,
    Event,
    Interruption,
    PlaybackMarkAck,
    STTEvent,
    STTEventType,
    TTSEvent,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.journal import InMemoryRingBuffer
from easycat.recipes import speak
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session._types import SessionParts
from easycat.session.actions import (
    CustomAction,
    EndCallAction,
    SessionAction,
    SessionActionResult,
    SessionActions,
    TransferCallAction,
)
from easycat.session.interruption import TtsChunk, _estimate_text_spoken
from easycat.session.turn_manager import TurnManagerState, TurnTakingConfig
from easycat.text.processors import PauseProcessor, PhoneticReplacementProcessor
from easycat.transports._webrtc_audio import OutboundAudioSource
from easycat.transports.pacing import TransportPacer
from easycat.tts.input import TTSInput

_FRAME_MS = 20
_FRAME = bytes(640)
_REPLY_FRAMES = 30
_REPLY = "One two three four five six seven eight nine ten."
_SPEECH_STARTS = b"\x01" * 320
_SPEECH_STOPS = b"\x02" * 320


def _frame(data: bytes = _FRAME) -> AudioChunk:
    return AudioChunk(data=data, format=PCM16_MONO_16K)


class _BufferingFarEnd:
    """Accepts audio at once and plays it back to back, like a phone provider."""

    def __init__(self) -> None:
        self.sent: list[AudioChunk] = []
        self.cleared_with_unheard_ms: list[float] = []
        self._plays_until = 0.0
        self._incoming: asyncio.Queue[AudioChunk | None] = asyncio.Queue()

    @property
    def unheard_ms(self) -> float:
        return max(0.0, self._plays_until - time.monotonic()) * 1000

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        while (chunk := await self._incoming.get()) is not None:
            yield chunk

    async def send_audio(self, chunk: AudioChunk) -> bool:
        self.sent.append(chunk)
        self._plays_until = max(self._plays_until, time.monotonic()) + chunk.duration_ms / 1000
        return True

    async def clear_audio(self) -> None:
        self.cleared_with_unheard_ms.append(self.unheard_ms)
        self._plays_until = 0.0

    def caller_starts(self) -> None:
        self._incoming.put_nowait(_frame(_SPEECH_STARTS))

    def caller_speaks(self) -> None:
        self.caller_starts()
        self._incoming.put_nowait(_frame(_SPEECH_STOPS))

    def caller_hangs_up(self) -> None:
        self._incoming.put_nowait(None)


class _MarkedVAD:
    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        if chunk.data == _SPEECH_STARTS:
            yield VADStartSpeaking()
        elif chunk.data == _SPEECH_STOPS:
            yield VADStopSpeaking()

    def configure(self, **_kwargs: object) -> None: ...


class _STT:
    def __init__(self) -> None:
        self._events: asyncio.Queue[STTEvent | None] = asyncio.Queue()

    async def start_stream(self) -> None:
        self._events = asyncio.Queue()

    async def send_audio(self, chunk: AudioChunk) -> None: ...

    async def end_stream(self) -> None:
        self._events.put_nowait(STTEvent(type=STTEventType.FINAL, text="hello"))
        self._events.put_nowait(None)

    async def events(self) -> AsyncIterator[STTEvent]:
        events = self._events
        while (event := await events.get()) is not None:
            yield event


class _TTS:
    """Makes ``frames`` frames per payload, at once unless ``pace_s`` is set."""

    def __init__(self, frames: int, *, pace_s: float = 0.0) -> None:
        self._frames = frames
        self._pace_s = pace_s

    async def synthesize(self, _payload: TTSInput) -> AsyncIterator[TTSEvent]:
        for _ in range(self._frames):
            if self._pace_s:
                await asyncio.sleep(self._pace_s)
            yield TTSEvent(type=TTSEventType.AUDIO, audio=_frame())

    async def stop(self) -> None: ...

    async def cancel(self) -> None: ...


class _Agent:
    def __init__(self, on_run: Callable[[], None] = lambda: None) -> None:
        self._on_run = on_run

    async def run(self, _text: str) -> str:
        self._on_run()
        return _REPLY


class _Call:
    """A running session plus the moments its events fired."""

    def __init__(self, **overrides: Any) -> None:
        self.far_end = overrides.setdefault("transport", _BufferingFarEnd())
        config: dict[str, Any] = {
            "agent": _Agent(),
            "journal": InMemoryRingBuffer(capacity=2000),
            "vad": _MarkedVAD(),
            "stt": _STT(),
            "tts": _TTS(_REPLY_FRAMES),
            "enable_noise_reduction": False,
            "turn_taking": TurnTakingConfig(end_of_turn_silence_ms=1),
        }
        self.session = Session(SessionParts(**{**config, **overrides}))
        self.unheard_at: dict[type[Event], list[float]] = {}
        for event_type in (BotStoppedSpeaking, Interruption):
            self.unheard_at[event_type] = []
            self.session.on(event_type, self._record)

    def _record(self, event: Event) -> None:
        self.unheard_at[type(event)].append(self.far_end.unheard_ms)

    @property
    def text_heard(self) -> list[str]:
        """What the agent was told the caller had heard, per interruption."""
        return [
            record.data["text_spoken"]
            for record in self.session.journal.read()
            if record.name == "assistant_interruption_notified"
        ]

    async def __aenter__(self) -> Self:
        await self.session.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.session.stop(force=True)

    async def reply_sent(self, frames: int = _REPLY_FRAMES) -> None:
        await _until(lambda: len(self.far_end.sent) >= frames)


async def _until(condition: Callable[[], object], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.002)


# ── Barge-in over the tail ─────────────────────────────────────────


async def test_bot_keeps_speaking_until_the_reply_has_been_heard() -> None:
    async with _Call() as call:
        call.far_end.caller_speaks()
        await call.reply_sent()
        await asyncio.sleep(0.05)

        # All 600 ms were sent at once; the caller has heard about 50 ms.
        assert call.session._turn_manager.state is TurnManagerState.BOT_SPEAKING

        await _until(lambda: call.unheard_at[BotStoppedSpeaking])
        assert call.unheard_at[BotStoppedSpeaking] == [pytest.approx(0, abs=25)]


async def test_a_turn_that_ends_during_a_segment_commit_gets_its_reply() -> None:
    class CommittingSTT(_STT):
        async def commit_segment(self) -> bool:
            await asyncio.sleep(0.2)
            return False

    async with _Call(stt=CommittingSTT()) as call:
        call.far_end.caller_speaks()
        await call.reply_sent()


async def test_speech_over_the_tail_interrupts_the_bot() -> None:
    async with _Call() as call:
        call.far_end.caller_speaks()
        await call.reply_sent()
        await asyncio.sleep(0.1)
        call.far_end.caller_starts()
        await _until(lambda: call.unheard_at[Interruption] and call.text_heard)

        [discarded_ms] = call.far_end.cleared_with_unheard_ms
        assert discarded_ms > 200
        # The agent's memory keeps only what was heard: a start of the reply.
        [heard] = call.text_heard
        assert heard and _REPLY.startswith(heard) and heard != _REPLY
        assert call.unheard_at[BotStoppedSpeaking] == []


async def test_playback_acknowledgement_ends_the_wait_early() -> None:
    class _FastAcknowledgingFarEnd(_BufferingFarEnd):
        """Reports the audio played before the send times suggest it could be."""

        session: Session

        async def send_playback_mark(self, name: str | None = None) -> str:
            assert name is not None
            asyncio.get_running_loop().call_soon(
                self.session._audio_output.on_playback_ack, PlaybackMarkAck(mark_name=name)
            )
            return name

    far_end = _FastAcknowledgingFarEnd()
    async with _Call(transport=far_end) as call:
        far_end.session = call.session
        far_end.caller_speaks()
        await _until(lambda: call.unheard_at[BotStoppedSpeaking])

        assert call.unheard_at[BotStoppedSpeaking][0] > 200


async def test_transport_that_stops_accepting_audio_does_not_hold_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("easycat.session._audio_output.SESSION_AUDIO_DRAIN_TIMEOUT_S", 0.05)

    class _StalledFarEnd(_BufferingFarEnd):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            if len(self.sent) == 3:
                await asyncio.Event().wait()
            return await super().send_audio(chunk)

    async with _Call(transport=_StalledFarEnd()) as call:
        call.far_end.caller_speaks()
        await _until(lambda: call.unheard_at[BotStoppedSpeaking])

        assert len(call.far_end.sent) == 3


# ── Replies longer than the transport can hold ─────────────────────


class _SmallBufferFarEnd(_BufferingFarEnd):
    """Rejects audio beyond 200 ms, and reports how much it still has to play."""

    rejected = 0

    def pending_playout_ms(self) -> float:
        return self.unheard_ms

    async def send_audio(self, chunk: AudioChunk) -> bool:
        if self.unheard_ms + chunk.duration_ms > 200:
            self.rejected += 1
            return False
        return await super().send_audio(chunk)


async def test_reply_longer_than_the_transport_buffer_is_heard_in_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("easycat.transports.pacing.TRANSPORT_LEAD_MS", 100)
    far_end = _SmallBufferFarEnd()
    async with _Call(transport=far_end) as call:
        far_end.caller_speaks()
        await _until(lambda: call.unheard_at[BotStoppedSpeaking])

        assert len(far_end.sent) == _REPLY_FRAMES
        assert far_end.rejected == 0


async def test_barge_in_drops_the_audio_waiting_for_room(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("easycat.transports.pacing.TRANSPORT_LEAD_MS", 100)
    far_end = _SmallBufferFarEnd()
    async with _Call(transport=far_end) as call:
        far_end.caller_speaks()
        await call.reply_sent(frames=8)
        far_end.caller_starts()
        await _until(lambda: call.unheard_at[Interruption])
        sent = len(far_end.sent)
        await asyncio.sleep(0.15)

        assert len(far_end.sent) == sent < _REPLY_FRAMES


async def test_speak_recipe_does_not_overrun_the_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("easycat.transports.pacing.TRANSPORT_LEAD_MS", 100)
    far_end = _SmallBufferFarEnd()

    assert await speak(far_end, _REPLY, tts=_TTS(_REPLY_FRAMES)) == (_REPLY_FRAMES, 0)


async def test_pacing_gives_up_when_playback_has_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("easycat.transports.pacing._STALL_TIMEOUT_S", 0.05)

    class _Paused:
        def pending_playout_ms(self) -> float:
            return 60_000

    pacer = TransportPacer()
    started = time.monotonic()
    for _ in range(100):
        await pacer.wait_for_room(_Paused())

    # One wait for the whole stall, not one per chunk.
    assert time.monotonic() - started < 1


async def test_pacing_resumes_when_playback_does(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("easycat.transports.pacing._STALL_TIMEOUT_S", 0.05)

    class _Speaker:
        pending = 6000.0

        def pending_playout_ms(self) -> float:
            return self.pending

    speaker, pacer = _Speaker(), TransportPacer()
    await pacer.wait_for_room(speaker)

    speaker.pending = 5900.0
    waiting = asyncio.create_task(pacer.wait_for_room(speaker))
    await asyncio.sleep(0.03)
    assert not waiting.done()
    speaker.pending = 4000.0
    await asyncio.wait_for(waiting, timeout=1)


async def test_playback_that_stops_does_not_hold_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("easycat.transports.pacing.TRANSPORT_LEAD_MS", 100)
    monkeypatch.setattr("easycat.transports.pacing._STALL_TIMEOUT_S", 0.05)
    monkeypatch.setattr("easycat.session._audio_output._PLAYOUT_STALL_S", 0.05)

    class _FrozenSpeaker(_BufferingFarEnd):
        def pending_playout_ms(self) -> float:
            return sum(chunk.duration_ms for chunk in self.sent)

    async with _Call(transport=_FrozenSpeaker()) as call:
        call.far_end.caller_speaks()
        started = time.monotonic()
        await _until(lambda: call.unheard_at[BotStoppedSpeaking])

        # Far less than one stall timeout for each of the 25 waiting frames.
        assert time.monotonic() - started < 0.6


async def test_chunks_longer_than_the_stall_timeout_are_not_a_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("easycat.transports.pacing.TRANSPORT_LEAD_MS", 100)
    monkeypatch.setattr("easycat.session._audio_output.SESSION_AUDIO_DRAIN_TIMEOUT_S", 0.06)

    class _Speaker(_BufferingFarEnd):
        def pending_playout_ms(self) -> float:
            return self.unheard_ms

    class _LongChunkTTS(_TTS):
        async def synthesize(self, _payload: TTSInput) -> AsyncIterator[TTSEvent]:
            for _ in range(3):
                yield TTSEvent(type=TTSEventType.AUDIO, audio=_frame(_FRAME * 12))

    async with _Call(transport=_Speaker(), tts=_LongChunkTTS(1)) as call:
        call.far_end.caller_speaks()
        await _until(lambda: call.unheard_at[BotStoppedSpeaking])

        assert len(call.far_end.sent) == 3
        assert call.unheard_at[BotStoppedSpeaking] == [pytest.approx(0, abs=25)]


async def test_transport_with_a_broken_playout_report_is_still_heard(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _BrokenReport(_BufferingFarEnd):
        def pending_playout_ms(self) -> float:
            raise OSError("no audio device")

    async with _Call(transport=_BrokenReport()) as call:
        call.far_end.caller_speaks()
        await _until(lambda: call.unheard_at[BotStoppedSpeaking])

        assert len(call.far_end.sent) == _REPLY_FRAMES
        # The end of playback is estimated instead.
        assert call.unheard_at[BotStoppedSpeaking] == [pytest.approx(0, abs=25)]
    warnings = [r for r in caplog.records if "pending_playout_ms() failed" in r.message]
    assert len(warnings) == 1


async def test_dropping_a_reply_that_waits_for_room_releases_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("easycat.transports.pacing.TRANSPORT_LEAD_MS", 100)
    far_end = _SmallBufferFarEnd()
    async with _Call(transport=far_end, tts=_TTS(200)) as call:
        prompt = asyncio.create_task(call.session.prompt_agent("Tell them the news.", role="user"))
        await call.reply_sent(frames=8)
        started = time.monotonic()
        await call.session.cancel_tts_playback()
        await asyncio.wait_for(prompt, timeout=5)

        assert time.monotonic() - started < 0.5


async def test_keypad_tones_count_as_audio_still_to_be_heard() -> None:
    async with _Call() as call:
        await call.session.play_dtmf_tones("55")
        await call.session._audio_output.await_playout(None, still_wanted=lambda: True)

        assert call.far_end.sent
        assert call.far_end.unheard_ms == pytest.approx(0, abs=25)


async def test_tones_after_an_acknowledged_reply_are_still_to_be_heard() -> None:
    turn = TurnContext("turn-1", CancelToken())
    turn.record_audio_sent(len(_FRAME), _FRAME_MS)
    turn.playback_ack_log.append((time.monotonic(), turn.audio_bytes_sent))
    assert turn.all_sent_audio_acknowledged

    async with _Call() as call:
        await call.session.play_dtmf_tones("55")
        await call.session._audio_output.await_playout(
            turn, still_wanted=lambda: True, confirm=True
        )

        assert call.far_end.unheard_ms == pytest.approx(0, abs=25)


async def test_audio_a_transport_cannot_clear_is_still_to_be_heard() -> None:
    class _FarEndWithoutClear(_BufferingFarEnd):
        clear_audio = None  # type: ignore[assignment]

    async with _Call(transport=_FarEndWithoutClear()) as call:
        call.far_end.caller_speaks()
        await call.reply_sent()
        await call.session.cancel_tts_playback()
        await call.session._audio_output.await_playout(None, still_wanted=lambda: True)

        assert call.far_end.unheard_ms == pytest.approx(0, abs=25)


# ── What the caller heard ──────────────────────────────────────────


async def test_barge_in_during_the_first_sentence_reports_what_was_heard() -> None:
    # Synthesis keeps pace with speech, so the barge-in stops it half-way.
    async with _Call(tts=_TTS(200, pace_s=_FRAME_MS / 1000)) as call:
        call.far_end.caller_speaks()
        await call.reply_sent(frames=25)
        call.far_end.caller_starts()
        await _until(lambda: call.text_heard)

        [heard] = call.text_heard
        assert heard and _REPLY.startswith(heard) and heard != _REPLY


def test_estimate_for_an_interrupted_sentence_uses_the_replys_own_pace() -> None:
    first = TtsChunk("0123456789", 1000, True)  # 100 bytes per character
    cut_off = TtsChunk("abcde fghij", 300, False)

    # 300 bytes is three characters of the second sentence, not all of it.
    assert _estimate_text_spoken([first, cut_off], 1300, bytes_per_second=1500) == "0123456789abc"


def test_estimate_for_an_interrupted_first_sentence_uses_a_typical_pace() -> None:
    cut_off = TtsChunk("abcde fghij klmno pqrst", 32000, False)

    # One second of 32 kB/s audio is about 15 characters, cut at a word.
    assert _estimate_text_spoken([cut_off], 32000, bytes_per_second=32000) == "abcde fghij "


async def test_cancelling_the_turn_over_the_tail_reports_what_was_heard() -> None:
    async with _Call() as call:
        call.far_end.caller_speaks()
        await call.reply_sent()
        await asyncio.sleep(0.2)
        await call.session.cancel_turn()

        [heard] = call.text_heard
        assert heard and _REPLY.startswith(heard) and heard != _REPLY


async def test_an_interrupted_agent_remembers_its_own_words_not_the_respelled_ones() -> None:
    spelled_for_the_voice = [
        PhoneticReplacementProcessor({"two": "tooooooooo", "ten": "tennn"}),
        PauseProcessor(r"three four", unit_pattern=r"\S+"),
    ]
    async with _Call(output_processors=spelled_for_the_voice) as call:
        call.far_end.caller_speaks()
        await call.reply_sent()
        await asyncio.sleep(0.3)
        call.far_end.caller_starts()
        await _until(lambda: call.text_heard)

        [heard] = call.text_heard
        assert "two" in heard and _REPLY.startswith(heard) and heard != _REPLY


@pytest.mark.parametrize(
    ("audio_heard", "remembered"),
    [
        (500, "Call "),  # part-way through the number
        (800, "Call 911 now, "),
        (1000, "Call 911 now, please."),
    ],
)
def test_words_heard_are_matched_to_what_the_agent_wrote(
    audio_heard: int, remembered: str
) -> None:
    voiced = "Call nine one one, now, please."
    chunk = TtsChunk(voiced, 1000, True, agent_text="Call 911 now, please.")

    assert _estimate_text_spoken([chunk], audio_heard) == remembered


def test_a_sentence_nobody_heard_adds_nothing_to_the_agents_memory() -> None:
    chunks = [
        TtsChunk("One.", 1000, True),
        TtsChunk("Hello.", 1000, True, agent_text="Please say Hello."),
    ]

    assert _estimate_text_spoken(chunks, 1000) == "One."


def test_a_very_long_rewritten_reply_is_matched_by_proportion() -> None:
    written = "word " * 4000
    chunk = TtsChunk("term " * 4000, 1000, True, agent_text=written)

    started = time.monotonic()
    assert _estimate_text_spoken([chunk], 500) == written[: len(written) // 2]
    assert time.monotonic() - started < 0.2


# ── Actions that end the audio ─────────────────────────────────────


class _RecordingExecutor:
    def __init__(self, far_end: _BufferingFarEnd) -> None:
        self._far_end = far_end
        self.unheard_ms: dict[type[SessionAction], float] = {}

    def supports(self, _action: SessionAction) -> bool:
        return True

    async def execute(self, _session: Session, action: SessionAction) -> SessionActionResult:
        self.unheard_ms[type(action)] = self._far_end.unheard_ms
        return SessionActionResult()


@pytest.mark.parametrize("action", [EndCallAction(), TransferCallAction(target="+15550100")])
async def test_action_that_drops_audio_waits_for_the_goodbye(action: SessionAction) -> None:
    actions = SessionActions()
    far_end = _BufferingFarEnd()
    executor = _RecordingExecutor(far_end)

    def _queue_actions() -> None:
        actions.enqueue(CustomAction(name="log"))
        actions.enqueue(action)

    async with _Call(
        transport=far_end,
        agent=_Agent(_queue_actions),
        session_actions=actions,
        action_executors=[executor],
    ) as call:
        far_end.caller_speaks()
        await _until(lambda: type(action) in executor.unheard_ms)

        assert executor.unheard_ms[type(action)] == pytest.approx(0, abs=25)
        # An action that leaves the audio alone does not wait.
        assert executor.unheard_ms[CustomAction] > 200
        assert len(call.far_end.sent) == _REPLY_FRAMES


# ── Graceful stop ──────────────────────────────────────────────────


async def test_graceful_stop_lets_the_caller_hear_the_reply() -> None:
    call = _Call(tts=_TTS(_REPLY_FRAMES, pace_s=0.005))
    await call.session.start()
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)

    await call.session.stop()

    assert len(call.far_end.sent) == _REPLY_FRAMES
    assert call.far_end.unheard_ms == pytest.approx(0, abs=25)


async def test_graceful_stop_does_not_wait_after_the_caller_hung_up() -> None:
    call = _Call(tts=_TTS(200, pace_s=0.02))
    await call.session.start()
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)
    started = time.monotonic()
    call.far_end.caller_hangs_up()

    await call.session.stop()

    assert time.monotonic() - started < 1


async def test_graceful_stop_notices_a_hang_up_behind_a_backlog_of_audio() -> None:
    class _SlowVAD(_MarkedVAD):
        async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
            if chunk.data == _FRAME:
                await asyncio.sleep(0.05)
            async for event in super().process(chunk):
                yield event

    call = _Call(tts=_TTS(200), vad=_SlowVAD())
    await call.session.start()
    call.far_end.caller_speaks()
    await call.reply_sent(frames=200)
    for _ in range(100):
        call.far_end._incoming.put_nowait(_frame())
    call.far_end.caller_hangs_up()
    started = time.monotonic()

    await call.session.stop()

    # Working through the backlog would take 5 s.
    assert time.monotonic() - started < 1


async def test_graceful_stop_wait_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("easycat.session._lifecycle.SESSION_GRACEFUL_SPOKEN_TURN_TIMEOUT_S", 0.05)
    call = _Call(tts=_TTS(200, pace_s=0.02))
    await call.session.start()
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)
    started = time.monotonic()

    await call.session.stop()

    assert time.monotonic() - started < 1
    assert len(call.far_end.sent) < 200


async def test_graceful_stop_lets_the_caller_hear_a_prompt() -> None:
    call = _Call(tts=_TTS(_REPLY_FRAMES, pace_s=0.005))
    await call.session.start()
    prompt = asyncio.create_task(call.session.prompt_agent("Tell them the news.", role="user"))
    await call.reply_sent(frames=2)

    await call.session.stop()

    assert len(call.far_end.sent) == _REPLY_FRAMES
    assert call.far_end.unheard_ms == pytest.approx(0, abs=25)
    await prompt


async def test_graceful_stop_during_a_prompt_does_not_wait_after_a_hang_up() -> None:
    call = _Call(tts=_TTS(200))
    await call.session.start()
    prompt = asyncio.create_task(call.session.prompt_agent("Tell them the news.", role="user"))
    await call.reply_sent(frames=200)
    started = time.monotonic()
    call.far_end.caller_hangs_up()

    await call.session.stop()

    assert time.monotonic() - started < 1
    await prompt


async def test_stop_from_a_call_ended_handler_does_not_wait() -> None:
    """A phone transport reports the hang-up, then ends the audio stream."""
    call = _Call(tts=_TTS(200))
    await call.session.start()

    async def _stop(_event: Event) -> None:
        await call.session.stop()

    call.session.on(CallEnded, _stop)
    call.far_end.caller_speaks()
    await call.reply_sent(frames=200)
    started = time.monotonic()

    await call.session.event_bus.emit(CallEnded(call_sid="CA1"))

    assert time.monotonic() - started < 1


async def test_graceful_stop_and_a_reply_that_ends_the_call_do_not_wait_for_each_other() -> None:
    actions = SessionActions()
    call = _Call(
        agent=_Agent(lambda: actions.end_call(reason="done")),
        session_actions=actions,
    )
    await call.session.start()
    call.far_end.caller_speaks()
    await call.reply_sent(frames=2)
    started = time.monotonic()

    await call.session.stop()

    # The goodbye lasts 0.6 s; the bound on a graceful stop is 10 s.
    assert time.monotonic() - started < 3
    assert call.far_end.unheard_ms == pytest.approx(0, abs=25)


async def test_stop_from_an_audio_out_handler_does_not_wait_for_itself() -> None:
    call = _Call(tts=_TTS(200))
    await call.session.start()
    took: list[float] = []

    async def _stop(_event: Event) -> None:
        if len(call.far_end.sent) == 5:
            started = time.monotonic()
            await call.session.stop()
            took.append(time.monotonic() - started)

    call.session.on(AudioOut, _stop)
    call.far_end.caller_speaks()
    await _until(lambda: took)

    assert took[0] < 1


# ── Greeting ───────────────────────────────────────────────────────


async def test_caller_can_interrupt_the_greeting() -> None:
    async with _Call(greeting="Welcome to the clinic.") as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await call.reply_sent()
        call.far_end.caller_starts()
        await _until(lambda: call.unheard_at[Interruption])

        [discarded_ms] = call.far_end.cleared_with_unheard_ms
        assert discarded_ms > 200

        # A warm transfer answers again; the greeting is not repeated.
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await asyncio.sleep(0.03)
        assert len(call.far_end.sent) == _REPLY_FRAMES


async def test_greeting_keeps_playing_while_the_call_is_being_classified() -> None:
    async with _Call(greeting="Welcome to the clinic.", audio_gate=lambda: True) as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await call.reply_sent()
        call.far_end.caller_starts()
        await _until(lambda: call.session._turn_manager.state is TurnManagerState.USER_SPEAKING)
        await asyncio.sleep(0.03)

        assert call.far_end.cleared_with_unheard_ms == []
        assert call.unheard_at[Interruption] == []


async def test_interrupted_greeting_does_not_count_against_the_callers_turn() -> None:
    async with _Call(greeting="Welcome to the clinic.") as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await call.reply_sent()
        call.far_end.caller_speaks()
        await _until(lambda: call.unheard_at[Interruption])

        [interruption] = [r for r in call.session.journal.read() if r.name == "interruption"]
        assert interruption.turn_id is None


async def test_caller_who_interrupts_the_greeting_hears_the_reply() -> None:
    async with _Call(greeting="Welcome to the clinic.") as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await call.reply_sent()
        call.far_end.caller_speaks()
        await _until(lambda: call.unheard_at[Interruption])

        await call.reply_sent(frames=2 * _REPLY_FRAMES)


async def test_one_interruption_for_a_reply_queued_behind_the_greeting() -> None:
    async with _Call(greeting="Welcome to the clinic.") as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await call.reply_sent()
        prompt = asyncio.create_task(call.session.prompt_agent("Tell them the news.", role="user"))
        await call.reply_sent(frames=2 * _REPLY_FRAMES)
        call.far_end.caller_starts()
        await _until(lambda: call.unheard_at[Interruption])
        await asyncio.sleep(0.05)

        assert len(call.unheard_at[Interruption]) == 1
        assert len(call.far_end.cleared_with_unheard_ms) == 1
        await asyncio.gather(prompt, return_exceptions=True)


async def test_speech_after_the_greeting_is_an_ordinary_turn() -> None:
    async with _Call(greeting="Hi.", tts=_TTS(3)) as call:
        await call.session.event_bus.emit(CallAnswered(call_sid="CA1"))
        await _until(lambda: call.session._greeting.spoken)
        await _until(lambda: call.session._greeting.task is None)
        call.far_end.caller_speaks()
        await call.reply_sent(frames=6)

        assert call.unheard_at[Interruption] == []


# ── WebRTC ─────────────────────────────────────────────────────────


def test_webrtc_reports_the_audio_it_has_yet_to_play() -> None:
    source = OutboundAudioSource()
    assert source.pending_playout_ms() == 0

    one_second = bytes(48000 * 2)
    source.enqueue(one_second, original_chunk=_frame())
    assert source.pending_playout_ms() == pytest.approx(1000)

    source._build_pcm_frame(960 * 2)  # one 20 ms frame goes out
    assert source.pending_playout_ms() == pytest.approx(980)

    source.clear()
    assert source.pending_playout_ms() == 0
