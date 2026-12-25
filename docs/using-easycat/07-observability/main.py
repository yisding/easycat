"""Chapter 7: Record EasyCat calls so that you can inspect them later.

    incidents  four scripted voice calls: good, slow, silent, wrong
    read       what the caller and the bot said in a bundle
    pair       the same two typed questions to two versions of an agent
    record     one of those two, at a path you choose

No mode needs a key, a microphone, or a network.

Dependencies:
    uv sync --group dev
    uv sync --extra debugger --group dev  # browser UI only

Run:
    uv run python docs/using-easycat/07-observability/main.py incidents OUTPUT_DIR
    uv run python docs/using-easycat/07-observability/main.py read PATH.bundle
    uv run python docs/using-easycat/07-observability/main.py record PATH.bundle
    uv run python docs/using-easycat/07-observability/main.py pair OUTPUT_DIR
"""

from __future__ import annotations

import argparse
import array
import asyncio
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from easycat import AudioChunk, RunBundle
from easycat.audio import PCM16_MONO_16K
from easycat.config import create_session, create_text_session
from easycat.events import BotStoppedSpeaking, Error
from easycat.session.turn_manager import TurnTakingConfig
from easycat.testing.scripted import (
    ScriptedTransport,
    ScriptedTTS,
    ScriptedVAD,
    scripted_turn_config,
)

Mode = Literal["incidents", "read", "pair", "record"]
Variant = Literal["baseline", "candidate"]


@dataclass(frozen=True)
class Options:
    mode: Mode
    path: Path
    variant: Variant


class SupportWorkflow:
    def __init__(self, variant: Variant) -> None:
        self.variant = variant

    async def on_user_turn(self, text: str) -> str:
        lowered = text.casefold()
        if "hour" in lowered or "open" in lowered:
            if self.variant == "baseline":
                return "Support is open from nine to five Pacific time."
            return "Support is open from eight to six Pacific time."
        if "contact" in lowered or "email" in lowered:
            if self.variant == "baseline":
                return "Email support@example.com."
            return "Use the help center before emailing support@example.com."
        return "I can explain support hours and contact options."


@dataclass(frozen=True)
class Call:
    """What goes on inside one scripted call."""

    heard: str = "what are your opening hours"  # what the STT makes of the question
    thinking_s: float = 0.4  # how long the agent takes to find its first word
    agent_fails: bool = False


CALLS = {
    "good": Call(),
    "slow": Call(thinking_s=2.8),
    "silent": Call(agent_fails=True),
    "wrong": Call(heard="what are your opening offers"),
}


class SupportDesk:
    """The agent. It behaves as the Call tells it to."""

    def __init__(self, call: Call) -> None:
        self.call = call

    async def on_user_turn(self, text: str):
        await asyncio.sleep(self.call.thinking_s)
        if self.call.agent_fails:
            raise RuntimeError("the model provider returned 503")
        if "hours" in text:
            yield "We are open from nine to five."
        else:
            yield "I can help with opening hours. Which day do you need?"


def tone(milliseconds: int = 20) -> AudioChunk:
    """A quiet hum, so that the recorded audio is not pure silence."""
    samples = PCM16_MONO_16K.sample_rate * milliseconds // 1000
    wave = array.array("h", (int(6000 * math.sin(i * 0.17)) for i in range(samples)))
    return AudioChunk(wave.tobytes(), PCM16_MONO_16K)


class PhoneLine(ScriptedTransport):
    """The caller speaks for one second, then listens. It plays audio in real time."""

    async def receive_audio(self):
        for _ in range(50):
            yield tone()
            await asyncio.sleep(0.02)
        await asyncio.Event().wait()

    async def send_audio(self, chunk: AudioChunk) -> bool:
        await asyncio.sleep(chunk.duration_ms / 1000)
        return await super().send_audio(chunk)


class Voice(ScriptedTTS):
    """The TTS. It needs 150 ms before the first sound, like a remote service."""

    async def synthesize(self, payload):
        await asyncio.sleep(0.15)
        async for event in super().synthesize(payload):
            yield event


def parse_options() -> Options:
    parser = argparse.ArgumentParser(
        description="Record scripted voice calls, one text bundle, or a text pair."
    )
    parser.add_argument("mode", choices=("incidents", "read", "pair", "record"))
    parser.add_argument("path", type=Path, help="A bundle path, or a directory for several.")
    parser.add_argument("--variant", choices=("baseline", "candidate"), default="baseline")
    args = parser.parse_args()
    return Options(
        mode=cast(Mode, args.mode),
        path=args.path,
        variant=cast(Variant, args.variant),
    )


async def record_bundle(path: Path, variant: Variant) -> None:
    session = create_text_session(agent=SupportWorkflow(variant), debug="full")
    async with session:
        await session.send_text("What are your support hours?")
        await session.send_text("How do I contact support?")

    records = list(session.journal.read())
    turn_ids = {record.turn_id for record in records if record.turn_id}
    session.export_debug_bundle(str(path), overwrite=True)
    print(f"{variant}: {len(records)} records, {len(turn_ids)} turns -> {path}")


async def record_call(path: Path, call: Call) -> None:
    config = scripted_turn_config(agent=SupportDesk(call), transcript=call.heard, debug="full")
    config.transport = PhoneLine()
    config.vad = ScriptedVAD(start_chunk=1, stop_chunk=50)
    config.tts = Voice([tone()] * 50)
    config.turn_taking = TurnTakingConfig()  # the normal wait: 500 ms of silence

    session = create_session(config)
    over = asyncio.Event()
    session.on((BotStoppedSpeaking, Error), lambda _event: over.set())
    async with session:
        await asyncio.wait_for(over.wait(), timeout=15)
    session.export_debug_bundle(str(path), overwrite=True)
    print(f"saved {path}")


def read_conversation(path: Path) -> None:
    speakers = {"stt_final": "caller", "agent_final": "bot"}
    for record in RunBundle.load(path).records():
        if record["name"] in speakers:
            print(f"{speakers[record['name']]:<8}{record['data']['text']}")


async def run(options: Options) -> None:
    if options.mode == "read":
        read_conversation(options.path)
        return
    if options.mode == "incidents":
        for name, call in CALLS.items():
            await record_call(options.path / f"{name}.bundle", call)
        return
    if options.mode == "record":
        await record_bundle(options.path, options.variant)
        return
    await record_bundle(options.path / "baseline.bundle", "baseline")
    await record_bundle(options.path / "candidate.bundle", "candidate")


def main() -> None:
    asyncio.run(run(parse_options()))


if __name__ == "__main__":
    main()
