from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator

import pytest

from easycat.agents.base import AgentBridgeEvent
from easycat.agents.runner import AgentRunner, AgentRunnerConfig
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.cancel import CancelToken
from easycat.config import create_session
from easycat.events import (
    AgentDelta,
    AgentFinal,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Error,
    Event,
    Interruption,
    STTEvent,
    STTEventType,
    STTFinal,
    STTPartial,
    TTSAudio,
    TTSEvent,
    TTSEventType,
    TurnEnded,
    TurnStarted,
)
from easycat.session.turn_manager import TurnMode, TurnTakingConfig
from tests._bridge_helpers import _TestBridgeBase

from .harness import (
    EventCollector,
    QueueTransport,
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    UpperAgent,
    make_chunk,
    make_test_config,
    patch_provider_factories,
)

pytestmark = pytest.mark.integration_local

FAST_TURN = TurnTakingConfig(end_of_turn_silence_ms=1)


# ── Test agents ──────────────────────────────────────────────────────


class EchoAgent:
    """Agent that echoes with a prefix."""

    async def run(self, text: str) -> str:
        return f"Echo: {text}"


class SlowAgent:
    """Agent that takes a configurable delay before responding."""

    def __init__(self, delay: float = 0.2) -> None:
        self._delay = delay

    async def run(self, text: str) -> str:
        await asyncio.sleep(self._delay)
        return text.upper()


class FailingAgent:
    """Agent that always raises."""

    async def run(self, text: str) -> str:
        raise RuntimeError("agent exploded")


class EmptyResponseAgent:
    """Agent that returns empty string."""

    async def run(self, text: str) -> str:
        return ""


class WhitespaceOnlyAgent:
    """Agent that returns only whitespace."""

    async def run(self, text: str) -> str:
        return "   \n  \t  "


class NewlineAgent:
    """Agent that returns newlines between words."""

    async def run(self, text: str) -> str:
        return "Hello\n\nWorld"


class SlowStreamingAgent(_TestBridgeBase):
    """Streaming agent with configurable delay between chunks."""

    def __init__(self, sentences: list[str], delay: float = 0.05) -> None:
        super().__init__()
        self._sentences = sentences
        self._delay = delay

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        accumulated = ""
        for sentence in self._sentences:
            if cancel_token and cancel_token.is_cancelled:
                break
            await asyncio.sleep(self._delay)
            accumulated += sentence
            yield AgentBridgeEvent(kind="text_delta", text=sentence)
        yield AgentBridgeEvent(kind="done", text=accumulated)


class MultiSentenceStreamingAgent(_TestBridgeBase):
    """Streaming agent yielding word-by-word deltas for sentence boundary testing."""

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        words = ["Hello", "world.", "How", "are", "you?", "I", "am", "fine."]
        accumulated = ""
        for i, word in enumerate(words):
            if cancel_token and cancel_token.is_cancelled:
                break
            token = word if i == 0 else " " + word
            accumulated += token
            yield AgentBridgeEvent(kind="text_delta", text=token)
        yield AgentBridgeEvent(kind="done", text=accumulated)


class StreamingAgentWithToolCall(_TestBridgeBase):
    """Streaming agent that makes a tool call mid-response."""

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="Before tool. ")
        yield AgentBridgeEvent(kind="tool_started", tool_name="lookup", call_id="call_1")
        yield AgentBridgeEvent(kind="tool_result", call_id="call_1", result="42")
        if cancel_token and cancel_token.is_cancelled:
            yield AgentBridgeEvent(kind="done", text="Before tool. ")
            return
        yield AgentBridgeEvent(kind="text_delta", text="After tool.")
        yield AgentBridgeEvent(kind="done", text="Before tool. After tool.")


class StreamingWhitespaceAgent(_TestBridgeBase):
    """Streaming agent that produces only whitespace deltas."""

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="   ")
        yield AgentBridgeEvent(kind="text_delta", text="\n\t")
        yield AgentBridgeEvent(kind="done", text="   \n\t")


class StreamingEmptyDoneAgent(_TestBridgeBase):
    """Streaming agent that yields deltas but DONE has empty text."""

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="Hello")
        yield AgentBridgeEvent(kind="done", text="")


class SlowToolCallAgent(_TestBridgeBase):
    """Streaming agent with a slow tool call that can be interrupted."""

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="Before. ")
        yield AgentBridgeEvent(kind="tool_started", tool_name="slow_tool", call_id="call_slow")
        await asyncio.sleep(0.3)
        yield AgentBridgeEvent(kind="tool_result", call_id="call_slow", result="result")
        if cancel_token and cancel_token.is_cancelled:
            yield AgentBridgeEvent(kind="done", text="Before. ")
            return
        yield AgentBridgeEvent(kind="text_delta", text="After.")
        yield AgentBridgeEvent(kind="done", text="Before. After.")


class StreamingMultiSentenceAgent(_TestBridgeBase):
    """Streaming agent that yields text word by word."""

    def __init__(self, text: str = "First sentence. Second sentence."):
        super().__init__()
        self._text = text

    async def invoke(
        self, turn_input, recorder, cancel_token: CancelToken | None = None
    ) -> AsyncIterator[AgentBridgeEvent]:
        words = self._text.split(" ")
        accumulated = ""
        for i, word in enumerate(words):
            if cancel_token and cancel_token.is_cancelled:
                break
            token = word if i == 0 else " " + word
            accumulated += token
            yield AgentBridgeEvent(kind="text_delta", text=token)
        yield AgentBridgeEvent(kind="done", text=accumulated)


class ZeroAudioTTS:
    """TTS that produces events with no audio data."""

    def __init__(self) -> None:
        self.payloads: list = []

    async def synthesize(self, payload):
        from easycat.tts.input import coerce_tts_input

        self.payloads.append(coerce_tts_input(payload))
        # Yield a markers event but no audio
        yield TTSEvent(
            type=TTSEventType.MARKERS,
            markers=[{"type": "word", "value": "test"}],
        )

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass


# ── Turn lifecycle ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_basic_turn_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """One whole turn: every event, in order, with its ids, and the state it leaves behind."""
    transport = QueueTransport()
    stt = ScriptedSTT(["hello world"], partials=[["hel", "hello"]])
    tts = RecordingTTS(chunk_sizes=(640, 640))
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    config = make_test_config(transport=transport, agent=UpperAgent(), turn_taking=FAST_TURN)
    session = create_session(config)
    states: dict[str, str] = {}
    session.event_bus.subscribe(
        Event, lambda event: states.setdefault(type(event).__name__, session.turn_state.value)
    )
    collector = EventCollector(session.event_bus)
    collector.subscribe(
        TurnStarted,
        STTPartial,
        TurnEnded,
        STTFinal,
        AgentFinal,
        BotStartedSpeaking,
        TTSAudio,
        BotStoppedSpeaking,
    )

    await session.start()
    try:
        assert session.turn_state.value == "idle"
        await transport.push_audio(make_chunk(), make_chunk())
        await collector.wait_for(BotStoppedSpeaking, timeout=3.0)
    finally:
        await transport.finish_input()
        await session.stop()

    events = collector.events
    order = list(dict.fromkeys(type(event).__name__ for event in events))
    before_reply = [name for name in order if name not in {"TTSAudio", "BotStartedSpeaking"}]
    assert before_reply == [
        "TurnStarted",
        "TurnEnded",
        "STTPartial",
        "STTFinal",
        "AgentFinal",
        "BotStoppedSpeaking",
    ]
    # The reply is streamed, so the first audio may come before the final text.
    assert order.index("STTFinal") < order.index("BotStartedSpeaking") < order.index("TTSAudio")
    assert order[-1] == "BotStoppedSpeaking"
    assert [e.text for e in events if isinstance(e, STTPartial)] == ["hel", "hello"]
    assert [e.text for e in events if isinstance(e, STTFinal)] == ["hello world"]
    assert [e.text for e in events if isinstance(e, AgentFinal)] == ["HELLO WORLD"]
    assert [len(e.chunk.data) for e in events if isinstance(e, TTSAudio)] == [640, 640]
    assert {e.session_id for e in events} == {session.session_id}
    assert len({e.turn_id for e in events}) == 1
    assert None not in {e.turn_id for e in events}
    assert states["TurnStarted"] == "listening"
    assert states["BotStartedSpeaking"] == "bot_speaking"
    assert states["BotStoppedSpeaking"] == "idle"


# ── Barge-in and interruption ────────────────────────────────────────


@pytest.mark.asyncio
async def test_barge_in_during_bot_speaking(monkeypatch: pytest.MonkeyPatch) -> None:
    """User speaks while bot is playing TTS -> should emit Interruption and start new turn."""
    transport = QueueTransport()
    stt = ScriptedSTT(["first", "second"])
    tts = RecordingTTS(chunk_sizes=(640, 640), chunk_delay_s=0.05)
    # First two chunks: start, stop. After waiting for bot to start speaking,
    # third chunk triggers barge-in start, fourth triggers stop.
    vad = ScriptedVAD(["start", "stop", "start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    config = make_test_config(transport=transport, agent=EchoAgent(), turn_taking=FAST_TURN)
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(TurnStarted, Interruption, AgentFinal, BotStartedSpeaking)

    await session.start()
    try:
        # First turn: start + stop
        await transport.push_audio(make_chunk(), make_chunk())

        # Wait for bot to actually start speaking before sending barge-in audio
        await collector.wait_for(BotStartedSpeaking, timeout=3.0)

        # Now send audio that triggers barge-in (VAD start during BOT_SPEAKING)
        await transport.push_audio(make_chunk(), make_chunk())

        interruption = await collector.wait_for(Interruption, timeout=3.0)
        assert interruption is not None

        # Second TurnStarted fires right after Interruption
        await collector.wait_for_count(TurnStarted, 2, timeout=2.0)
    finally:
        await transport.finish_input()
        await session.stop()


# ── Streaming agents ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_streaming_agent_with_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Streaming agent with tool calls should emit tool events and complete normally."""
    transport = QueueTransport()
    stt = ScriptedSTT(["lookup something"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    from easycat.events import ToolCallResult, ToolCallStarted

    agent = StreamingAgentWithToolCall()
    config = make_test_config(transport=transport, agent=agent, turn_taking=FAST_TURN)
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(ToolCallStarted, ToolCallResult, AgentFinal, AgentDelta)

    await session.start()
    try:
        await transport.push_audio(make_chunk(), make_chunk())
        agent_final = await collector.wait_for(AgentFinal, timeout=3.0)
        assert "Before tool" in agent_final.text
        assert "After tool" in agent_final.text

        tool_starts = [e for e in collector.events if isinstance(e, ToolCallStarted)]
        tool_results = [e for e in collector.events if isinstance(e, ToolCallResult)]
        assert len(tool_starts) == 1
        assert len(tool_results) == 1
        assert tool_results[0].result == "42"
    finally:
        await transport.finish_input()
        await session.stop()


@pytest.mark.asyncio
async def test_streaming_agent_interrupted_mid_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Barge-in during a tool call should drain the tool then stop."""
    transport = QueueTransport()
    stt = ScriptedSTT(["start tool"])
    tts = RecordingTTS(chunk_sizes=(640, 640), chunk_delay_s=0.02)
    # start, stop (first turn), then start (barge-in during TTS/tool)
    vad = ScriptedVAD(["start", "stop", "start"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    config = make_test_config(
        transport=transport,
        agent=SlowToolCallAgent(),
        turn_taking=FAST_TURN,
    )
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(TurnStarted, BotStartedSpeaking, Interruption, Error)

    await session.start()
    try:
        # First turn
        await transport.push_audio(make_chunk(), make_chunk())
        await collector.wait_for(BotStartedSpeaking, timeout=3.0)

        # Barge-in during TTS playback
        await transport.push_audio(make_chunk())
        await collector.wait_for(Interruption, timeout=3.0)

        # Should not crash
        errors = [e for e in collector.events if isinstance(e, Error)]
        assert len(errors) == 0
    finally:
        await transport.finish_input()
        await session.stop()


# ── Push-to-talk ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_push_to_talk_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Push-to-talk mode should ignore VAD and only respond to manual start/end."""
    transport = QueueTransport()
    stt = ScriptedSTT(["manual turn"])
    tts = RecordingTTS(chunk_sizes=(640,))
    # VAD events that should be ignored in PTT mode
    vad = ScriptedVAD(["start", "stop", "start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    ptt_config = TurnTakingConfig(end_of_turn_silence_ms=1, mode=TurnMode.PUSH_TO_TALK)
    config = make_test_config(transport=transport, agent=UpperAgent(), turn_taking=ptt_config)
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(TurnStarted, AgentFinal)

    await session.start()
    try:
        # Send audio that triggers VAD events (should be ignored)
        for _ in range(4):
            await transport.push_audio(make_chunk())

        await asyncio.sleep(0.3)
        # No turn should have started from VAD
        turn_starts = [e for e in collector.events if isinstance(e, TurnStarted)]
        assert len(turn_starts) == 0, "VAD events should be ignored in push-to-talk mode"

        # Now manually start and end a turn
        await session.start_turn()
        await transport.push_audio(make_chunk())
        await session.end_turn()

        agent_final = await collector.wait_for(AgentFinal, timeout=3.0)
        assert agent_final.text == "MANUAL TURN"
    finally:
        await transport.finish_input()
        await session.stop()


# ── Cancellation ─────────────────────────────────────────────────────


# ── Session lifecycle ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_runner_history_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AgentRunner should maintain conversation history across turns."""
    transport = QueueTransport()
    stt = ScriptedSTT(["first message", "second message"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop", "noop", "noop", "start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    inner_agent = UpperAgent()
    runner = AgentRunner(inner_agent, AgentRunnerConfig(timeout=5.0))

    config = make_test_config(
        transport=transport,
        agent=runner,
        turn_taking=FAST_TURN,
    )
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(AgentFinal, BotStoppedSpeaking)

    await session.start()
    try:
        # Turn 1
        await transport.push_audio(make_chunk(), make_chunk())
        first = await collector.wait_for(AgentFinal, timeout=3.0)
        assert first.text == "FIRST MESSAGE"
        await collector.wait_for(BotStoppedSpeaking, timeout=3.0)

        # Turn 2
        for _ in range(4):
            await transport.push_audio(make_chunk())
        second = await collector.wait_for(
            AgentFinal,
            predicate=lambda e: e.text == "SECOND MESSAGE",
            timeout=3.0,
        )
        assert second.text == "SECOND MESSAGE"

        # Verify history has both turns
        history = runner.history
        user_msgs = [h for h in history if h.get("role") == "user"]
        asst_msgs = [h for h in history if h.get("role") == "assistant"]
        assert len(user_msgs) == 2
        assert len(asst_msgs) == 2
        assert user_msgs[0]["content"] == "first message"
        assert asst_msgs[0]["content"] == "FIRST MESSAGE"
    finally:
        await transport.finish_input()
        await session.stop()


@pytest.mark.asyncio
async def test_agent_runner_history_cleared_on_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reset_state() should clear agent conversation history."""
    transport = QueueTransport()
    stt = ScriptedSTT(["hello", "world"])
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD(["start", "stop", "noop", "noop", "start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    inner_agent = UpperAgent()
    runner = AgentRunner(inner_agent, AgentRunnerConfig(timeout=5.0))

    config = make_test_config(
        transport=transport,
        agent=runner,
        turn_taking=FAST_TURN,
    )
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(AgentFinal, BotStoppedSpeaking)

    await session.start()
    try:
        # Turn 1
        await transport.push_audio(make_chunk(), make_chunk())
        await collector.wait_for(AgentFinal, timeout=3.0)
        await collector.wait_for(BotStoppedSpeaking, timeout=3.0)

        assert len(runner.history) > 0

        # Reset clears history
        await session.reset_state()
        assert len(runner.history) == 0
        assert stt.end_calls == 1

        # Turn 2 should work with clean history
        for _ in range(4):
            await transport.push_audio(make_chunk())
        second = await collector.wait_for(
            AgentFinal,
            predicate=lambda e: e.text == "WORLD",
            timeout=3.0,
        )
        assert second.text == "WORLD"
        assert len(runner.history) == 2  # user + assistant
        assert stt.end_calls == 2
    finally:
        await transport.finish_input()
        await session.stop()


# ── Event system ─────────────────────────────────────────────────────


# ── Edge cases ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_auto_turn_from_stt_final_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """auto_turn_from_stt_final: STT final should trigger turn end."""
    transport = QueueTransport()

    class AutoTurnSTT:
        """STT that emits final after receiving some audio."""

        def __init__(self) -> None:
            self._events: asyncio.Queue[STTEvent | None] = asyncio.Queue()
            self._audio_count = 0

        async def start_stream(self) -> None:
            self._events = asyncio.Queue()
            self._audio_count = 0

        async def send_audio(self, chunk) -> None:
            self._audio_count += 1
            if self._audio_count == 2:
                await self._events.put(STTEvent(type=STTEventType.FINAL, text="auto turn"))
                await self._events.put(None)

        async def end_stream(self) -> None:
            if not self._events.empty():
                return
            await self._events.put(None)

        async def events(self) -> AsyncIterator[STTEvent]:
            while True:
                event = await self._events.get()
                if event is None:
                    break
                yield event

    stt = AutoTurnSTT()
    tts = RecordingTTS(chunk_sizes=(640,))
    vad = ScriptedVAD([])  # VAD disabled in auto_turn mode
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    config = make_test_config(transport=transport, agent=UpperAgent(), turn_taking=FAST_TURN)

    # Manually set auto_turn mode
    session = create_session(config)
    session._auto_turn_from_stt_final = True
    session._enable_vad = False

    collector = EventCollector(session.event_bus)
    collector.subscribe(TurnStarted, STTFinal, AgentFinal, TurnEnded)

    await session.start()
    try:
        # Send audio with speech energy to trigger auto-turn
        # Need chunks with non-zero PCM data to pass energy check
        speech_data = struct.pack("<" + "h" * 320, *([5000] * 320))
        speech_chunk = AudioChunk(data=speech_data, format=PCM16_MONO_16K)
        for _ in range(4):
            await transport.push_audio(speech_chunk)

        agent_final = await collector.wait_for(AgentFinal, timeout=3.0)
        assert agent_final.text == "AUTO TURN"
    finally:
        await transport.finish_input()
        await session.stop()


@pytest.mark.asyncio
async def test_tts_produces_no_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TTS producing markers but no audio should not crash or hang."""
    transport = QueueTransport()
    stt = ScriptedSTT(["hello"])
    tts = ZeroAudioTTS()
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(monkeypatch, stt=stt, tts=tts, vad=vad)

    config = make_test_config(
        transport=transport,
        agent=UpperAgent(),
        turn_taking=FAST_TURN,
    )
    session = create_session(config)
    collector = EventCollector(session.event_bus)
    collector.subscribe(AgentFinal, BotStoppedSpeaking, Error)

    await session.start()
    try:
        await transport.push_audio(make_chunk(), make_chunk())
        agent_final = await collector.wait_for(AgentFinal, timeout=3.0)
        assert agent_final.text == "HELLO"

        # Wait for TTS to complete
        await asyncio.sleep(0.3)

        # No audio should have been sent to transport
        assert len(transport.sent) == 0

        errors = [e for e in collector.events if isinstance(e, Error)]
        assert len(errors) == 0
    finally:
        await transport.finish_input()
        await session.stop()
