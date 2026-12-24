"""Chapter 14 — interrupt four agents and compare what each one remembers.

Every agent writes the same weather forecast, one word every 40 ms. Half a second after
the bot starts to speak, the caller talks over it. The probe then prints how much the
agent had written, how much the caller had heard, and what the agent's own history says.

The microphone, VAD, STT, and TTS are small fakes. The turn handling, sentence splitting,
cancellation, and history repair are a real EasyCat ``Session``. You need no API key,
microphone, or speaker.

    uv run python docs/teaching/14-bring-your-own-agent/barge_in_probe.py
"""

from __future__ import annotations

import asyncio
import json
import os

from easycat import EasyConfig, create_session
from easycat.events import (
    BotStartedSpeaking,
    Interruption,
    STTEvent,
    STTEventType,
    VADStartSpeaking,
)
from easycat.stubs import ScriptedSTT, ScriptedTransport, ScriptedTTS, ScriptedVAD
from easycat.turn_manager import TurnManagerConfig

FORECAST = (
    "Monday is sunny. Tuesday brings rain. Wednesday is windy. Thursday is cold. "
    "Friday is warm. Saturday is cloudy. Sunday is clear."
)
SECONDS_PER_WORD = 0.04
INTERRUPT_AFTER_S = 0.5


class Forecaster:
    """What all four agents share: a slow model and a private history."""

    def __init__(self) -> None:
        self.words_written = 0
        self.history: list[dict[str, str]] = []

    async def write_reply(self, text: str, cancel_token=None):
        self.history.append({"role": "user", "content": text})
        written = ""
        try:
            for word in FORECAST.split():
                if cancel_token is not None and cancel_token.is_cancelled:
                    break
                await asyncio.sleep(SECONDS_PER_WORD)
                self.words_written += 1
                written += f"{word} "
                yield f"{word} "
        finally:
            # Runs on a normal end and when EasyCat closes the generator early.
            self.history.append({"role": "assistant", "content": written.strip()})


class WholeReply(Forecaster):
    """Rung 1: return the finished text."""

    async def run(self, text: str) -> str:
        return "".join([word async for word in self.write_reply(text)])


class Streaming(Forecaster):
    """Rung 2: hand over each word as soon as it exists."""

    async def on_user_turn(self, text: str):
        async for word in self.write_reply(text):
            yield word


class StreamingWithRepair(Streaming):
    """Rung 2 plus the hook that corrects the history."""

    def apply_interruption(self, delivered_text, mode) -> None:
        self.history[-1]["content"] = delivered_text


class Deep(StreamingWithRepair):
    """Rung 3: also receive the journal recorder and the cancel token."""

    async def on_user_turn(self, text: str, *, recorder, cancel_token):
        async for word in self.write_reply(text, cancel_token):
            yield word


class PhoneLine(ScriptedTransport):
    """20 ms of silence in every 20 ms, and a speaker that plays in real time."""

    async def receive_audio(self):
        for chunk in self._chunks:
            await asyncio.sleep(0.02)
            yield chunk

    async def send_audio(self, chunk) -> bool:
        await asyncio.sleep(0.02)
        return True


class Caller(ScriptedVAD):
    """Speaks once at the start, then again when told to interrupt."""

    interrupting = False

    async def process(self, chunk):
        async for event in super().process(chunk):
            yield event
        if self.interrupting:
            self.interrupting = False
            yield VADStartSpeaking()


class QuickSTT(ScriptedSTT):
    """Recognise the question as soon as EasyCat asks for it."""

    async def commit_segment(self) -> bool:
        await self._events.put(STTEvent(type=STTEventType.FINAL, text=self._transcript))
        return True

    async def end_stream(self) -> None:
        await self._events.put(None)


class SteadyTTS(ScriptedTTS):
    """Produce 200 ms of speech per word, twice as fast as it plays."""

    async def synthesize(self, payload):
        for _ in range(10 * len(payload.text.split())):
            await asyncio.sleep(0.01)
            async for event in super().synthesize(payload):
                yield event


async def interrupt(agent: Forecaster) -> dict[str, object]:
    caller = Caller(start_chunk=2, stop_chunk=12)
    session = create_session(
        EasyConfig(
            agent=agent,
            transport=PhoneLine(400),
            vad=caller,
            stt=QuickSTT("What is the weather this week?"),
            tts=SteadyTTS(),
            turn_taking=TurnManagerConfig(end_of_turn_silence_ms=100),
            smart_turn=False,
        )
    )
    interrupted = asyncio.Event()
    loop = asyncio.get_running_loop()
    session.event_bus.subscribe(
        BotStartedSpeaking,
        lambda _event: loop.call_later(INTERRUPT_AFTER_S, setattr, caller, "interrupting", True),
    )
    session.event_bus.subscribe(Interruption, lambda _event: interrupted.set())
    async with session:
        await asyncio.wait_for(interrupted.wait(), timeout=20)
        await asyncio.sleep(0.2)  # let the cancelled reply finish its bookkeeping

    records = session.journal.read()
    asked = next(r for r in records if r.name == "agent_request_started").timing.mono_ns
    heard = next(r for r in records if r.name == "tts_audio").timing.mono_ns
    repair = next(r for r in records if r.name == "assistant_interruption_notified")
    return {
        "first_audio_ms": round((heard - asked) / 1e6),
        "words_written": agent.words_written,
        "caller_heard": repair.data["text_spoken"].strip(),
        "agent_remembers": agent.history[1]["content"].strip(),
    }


AGENTS = {
    "run()": WholeReply,
    "on_user_turn": Streaming,
    "on_user_turn + apply_interruption": StreamingWithRepair,
    "deep mode + apply_interruption": Deep,
}


async def probe() -> dict[str, object]:
    # Four separate sessions on one event loop, each with its own caller.
    results = await asyncio.gather(*(interrupt(agent()) for agent in AGENTS.values()))
    rows = dict(zip(AGENTS, results, strict=True))
    for name, row in rows.items():
        repaired = row["agent_remembers"] == row["caller_heard"]
        if repaired != name.endswith("apply_interruption"):
            raise SystemExit(f"{name}: unexpected history {row}")
    return rows


if __name__ == "__main__":
    os.environ.setdefault("EASYCAT_LOG_LEVEL", "error")  # keep the output to one JSON document
    print(json.dumps(asyncio.run(probe()), indent=2))
