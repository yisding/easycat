"""Chapter 13 — swap one provider at a time and see what the caller gains.

Each row below is the same bot with one part exchanged. The STT, agent, and TTS are
fakes that wait for a known time and then answer, so you can check the arithmetic.
Everything between them (VAD handling, end-of-turn timer, sentence splitting, TTS
scheduling, journal) is a real EasyCat ``Session``. No API key, microphone, or speaker.

    uv run python docs/teaching/13-swap-providers-and-transports/critical_path_probe.py

The provider speeds are invented round numbers. They are not measurements of any
real provider.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, replace

from easycat.config import EasyConfig, create_session
from easycat.events import BotStoppedSpeaking, STTEvent, STTEventType
from easycat.session.turn_manager import TurnTakingConfig
from easycat.testing.scripted import ScriptedSTT, ScriptedTransport, ScriptedTTS, ScriptedVAD

FRAME_S = 0.02


@dataclass(frozen=True)
class Parts:
    """How long each fake provider takes, and what the STT writes."""

    stt_final_ms: int = 300
    transcript: str = "what time is it"
    agent_first_token_ms: int = 400
    tts_first_byte_ms: int = 150


BASELINE = Parts()
SWAPS = {
    "baseline": BASELINE,
    "faster STT": replace(BASELINE, stt_final_ms=30),
    "slower STT": replace(BASELINE, stt_final_ms=900),
    "STT that writes punctuation": replace(BASELINE, transcript="What time is it?"),
    "faster agent": replace(BASELINE, agent_first_token_ms=130),
}


class PacedTransport(ScriptedTransport):
    """Deliver one silent 20 ms microphone frame every 20 ms, as a real mic would."""

    async def receive_audio(self):
        for chunk in self._chunks:
            await asyncio.sleep(FRAME_S)
            yield chunk


class SlowSTT(ScriptedSTT):
    """Return the final transcript a fixed time after EasyCat asks for it."""

    def __init__(self, parts: Parts) -> None:
        super().__init__(parts.transcript)
        self._delay_s = parts.stt_final_ms / 1000
        self._finalising: asyncio.Task[None] | None = None

    async def commit_segment(self) -> bool:
        self._finalising = asyncio.create_task(self._finalise())
        return True

    async def _finalise(self) -> None:
        await asyncio.sleep(self._delay_s)
        await self._events.put(STTEvent(type=STTEventType.FINAL, text=self._transcript))

    async def end_stream(self) -> None:
        if self._finalising is not None:
            await self._finalising
        await self._events.put(None)


class SlowAgent:
    """Think for a fixed time, then stream a short reply."""

    def __init__(self, parts: Parts) -> None:
        self._delay_s = parts.agent_first_token_ms / 1000

    async def on_user_turn(self, text: str):
        await asyncio.sleep(self._delay_s)
        yield "It is noon."


class SlowTTS(ScriptedTTS):
    """Take a fixed time to produce the first piece of audio."""

    def __init__(self, parts: Parts) -> None:
        super().__init__()
        self._delay_s = parts.tts_first_byte_ms / 1000

    async def synthesize(self, payload):
        await asyncio.sleep(self._delay_s)
        async for event in super().synthesize(payload):
            yield event


def predict_ms(parts: Parts) -> int:
    """The chapter's rule: a race between two clocks, then two waits in a row."""
    timer = TurnTakingConfig()
    ends_a_sentence = parts.transcript.endswith((".", "!", "?"))
    endpoint_wait = (
        timer.punctuated_end_of_turn_silence_ms
        if ends_a_sentence
        else timer.end_of_turn_silence_ms
    )
    return (
        max(endpoint_wait, parts.stt_final_ms)
        + parts.agent_first_token_ms
        + parts.tts_first_byte_ms
    )


async def measure(parts: Parts) -> dict[str, int]:
    """Run one spoken turn and read the milestone times from its journal."""
    session = create_session(
        EasyConfig(
            transport=PacedTransport(200),
            vad=ScriptedVAD(start_chunk=2, stop_chunk=20),
            stt=SlowSTT(parts),
            agent=SlowAgent(parts),
            tts=SlowTTS(parts),
            smart_turn=False,
        )
    )
    replied = asyncio.Event()
    session.on(BotStoppedSpeaking, lambda _event: replied.set())
    async with session:
        await asyncio.wait_for(replied.wait(), timeout=20)

    first_seen: dict[str, int] = {}
    for record in session.journal.read():
        first_seen.setdefault(record.name, record.timing.mono_ns)
    quiet = first_seen["vad_stop_speaking"]
    return {
        label: round((first_seen[name] - quiet) / 1e6)
        for label, name in (
            ("stt_final", "stt_final"),
            ("turn_ended", "turn_ended"),
            ("first_token", "agent_delta"),
            ("first_audio", "tts_audio"),
        )
    }


async def probe() -> dict[str, object]:
    # Five separate sessions on one event loop, so the whole table takes about two seconds.
    measured = await asyncio.gather(*(measure(parts) for parts in SWAPS.values()))
    rows = {}
    for (name, parts), times in zip(SWAPS.items(), measured, strict=True):
        expected = predict_ms(parts)
        lateness = times["first_audio"] - expected
        if lateness > 1000:
            raise SystemExit(f"{name} ran {lateness} ms late: a busy computer. Run it again.")
        if lateness < -10:
            raise SystemExit(f"{name}: the rule says {expected} ms, but measured {times}")
        rows[name] = {"rule_predicts": expected, **times}
    return {"unit": "ms after the VAD reports that the caller went quiet", "swaps": rows}


if __name__ == "__main__":
    os.environ.setdefault("EASYCAT_LOG_LEVEL", "error")  # keep the output to one JSON document
    print(json.dumps(asyncio.run(probe()), indent=2))
