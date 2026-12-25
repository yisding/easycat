"""Shared helpers for session streaming tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.audio.noise_reduction import PassthroughNoiseReducer
from easycat.cancel import CancelToken
from easycat.events import TTSEvent, TTSEventType
from easycat.session import Session
from easycat.session._types import SessionParts
from easycat.session.turn_manager import TurnTakingConfig
from easycat.tts.input import TTSInput
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeSTT, FakeTransport, FakeTTS, FakeVAD

_FAST_TURN = TurnTakingConfig(end_of_turn_silence_ms=1)


def _chunk(n: int = 320) -> AudioChunk:
    return AudioChunk(data=bytes(n), format=PCM16_MONO_16K)


def make_voice_session(agent: Any, **parts: Any) -> Session:
    """Make a voice session around ``agent``, with fakes for the parts that are not given."""
    defaults: dict[str, Any] = {
        "transport": FakeTransport(),
        "vad": FakeVAD(),
        "stt": FakeSTT(transcript="hello"),
        "tts": FakeTTS(),
        "noise_reducer": PassthroughNoiseReducer(),
        "turn_taking": _FAST_TURN,
    }
    return Session(SessionParts(agent=agent, **(defaults | parts)))


class HeldOpenTransport(FakeTransport):
    """Yields its chunks, and then keeps the call open until it is disconnected."""

    def __init__(self, chunks: list[AudioChunk]) -> None:
        super().__init__(chunks=chunks)
        self._closed = asyncio.Event()

    async def disconnect(self) -> None:
        await super().disconnect()
        self._closed.set()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        for chunk in self.chunks:
            yield chunk
        await self._closed.wait()


class ScriptedAgent(_TestBridgeBase):
    """Streams the same events in every turn."""

    def __init__(self, *events: AgentBridgeEvent) -> None:
        super().__init__()
        self._events = events

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        for event in self._events:
            yield event


def text_reply(*deltas: str) -> list[AgentBridgeEvent]:
    """The events of a reply that comes in the given pieces."""
    return [
        *(AgentBridgeEvent(kind="text_delta", text=delta) for delta in deltas),
        AgentBridgeEvent(kind="done", text="".join(deltas)),
    ]


class ContextCapturingBridge(_TestBridgeBase):
    def __init__(self, response_prefix: str = "reply") -> None:
        super().__init__()
        self.response_prefix = response_prefix
        self.contexts: list[list[dict[str, str]]] = []
        self.inputs: list[AgentTurnInput] = []

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        self.inputs.append(turn_input)
        self.contexts.append(list(turn_input.context))
        yield AgentBridgeEvent(kind="done", text=f"{self.response_prefix}:{turn_input.text}")


class SlowStreamingAgent(_TestBridgeBase):
    """Agent that streams slowly — useful for barge-in testing."""

    _WORDS = ("slow ", "streaming ", "response ", "that ", "keeps ", "going.")

    def __init__(self) -> None:
        super().__init__()
        self.cancel_observed = asyncio.Event()

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        for word in self._WORDS:
            if cancel_token and cancel_token.is_cancelled:
                self.cancel_observed.set()
                break
            yield AgentBridgeEvent(kind="text_delta", text=word)
            await asyncio.sleep(0.05)
        yield AgentBridgeEvent(kind="done", text="".join(self._WORDS))


class FailingStreamingAgent(_TestBridgeBase):
    """Agent that raises during streaming."""

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="start ")
        raise RuntimeError("agent failed mid-stream")


class TimeoutThenRecoverStreamingAgent(_TestBridgeBase):
    """Agent that times out once, then succeeds on the next turn."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(0.05)
            return

        yield AgentBridgeEvent(kind="text_delta", text="Recovered.")
        yield AgentBridgeEvent(kind="done", text="Recovered.")


class TimeoutThenRecoverTTS(FakeTTS):
    """TTS that times out once before producing any audio, then recovers."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.cancels = 0

    async def cancel(self) -> None:
        self.cancels += 1

    async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
        self.calls += 1
        self.synthesized_texts.append(payload.text)
        if self.calls == 1:
            await asyncio.sleep(0.05)
        yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())


class SlowToolCallingAgent(_TestBridgeBase):
    """Says half a sentence, and then runs a tool long enough to be interrupted in it."""

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="Let me look")
        yield AgentBridgeEvent(
            kind="tool_started", tool_name="database_update", call_id="call_xyz"
        )
        yield AgentBridgeEvent(kind="tool_delta", call_id="call_xyz", text="updating...")
        await asyncio.sleep(0.1)
        yield AgentBridgeEvent(kind="tool_result", call_id="call_xyz", result="row updated")
        yield AgentBridgeEvent(kind="text_delta", text="Done!")
        yield AgentBridgeEvent(kind="done", text="Done!")


class FastDoneAgent(ScriptedAgent):
    """Answers at once, and says when it has."""

    def __init__(self) -> None:
        super().__init__(*text_reply("Quick reply."))
        self.finished = asyncio.Event()

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        async for event in super().invoke(turn_input, recorder, cancel_token):
            yield event
        self.finished.set()


class SlowStartTTS(FakeTTS):
    """TTS that starts playback, then waits before yielding audio."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
        self.synthesized_texts.append(payload.text)
        self.started.set()
        await asyncio.sleep(0.1)
        yield TTSEvent(type=TTSEventType.AUDIO, audio=_chunk())


class StartSignalingTTS(FakeTTS):
    """Tells when the first synthesis has started."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def synthesize(self, payload: TTSInput) -> AsyncIterator[TTSEvent]:
        self.started.set()
        async for event in super().synthesize(payload):
            yield event
