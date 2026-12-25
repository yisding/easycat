"""One spoken turn through a real EasyCat Session, read back from its journal.

You need no API key, microphone, or speaker:

    uv run python docs/teaching/11-journal/real_turn.py
    uv run python docs/teaching/11-journal/real_turn.py --save .easycat/real_turn.bundle

The microphone, VAD, STT, agent, and TTS are small fakes that wait about as long as
real ones do. Everything between them is EasyCat, and every line printed comes from
a record that EasyCat wrote. Times count from the moment the VAD reported silence.
"""

import argparse
import asyncio
import collections
import contextlib
import json
import os
from pathlib import Path

# The start-up log line goes to stderr. Here only the journal should speak.
os.environ.setdefault("EASYCAT_LOG_LEVEL", "warning")

from easycat import AudioChunk
from easycat.audio import PCM16_MONO_16K
from easycat.config import EasyConfig, create_session
from easycat.events import BotStoppedSpeaking, STTEvent, STTEventType, TTSEvent, TTSEventType
from easycat.testing.scripted import ScriptedTransport, ScriptedTTS, ScriptedVAD

FRAME_MS = 20
FRAME = AudioChunk(bytes(PCM16_MONO_16K.sample_rate * 2 * FRAME_MS // 1000), PCM16_MONO_16K)
STT_DELAY_S = 0.20  # from "transcribe this" to the final transcript
LLM_FIRST_TOKEN_S = 0.35
TTS_FIRST_AUDIO_S = 0.12
GIVE_UP_AFTER_S = 10

USER_SAYS = "what time is it"
BOT_SAYS = "It is ten past three."


class Line(ScriptedTransport):
    """Sends 20 ms frames in real time and takes as long to play one as to hear one."""

    async def receive_audio(self):
        while True:
            yield FRAME
            await asyncio.sleep(FRAME_MS / 1000)

    async def send_audio(self, chunk: AudioChunk) -> bool:
        await asyncio.sleep(chunk.duration_ms / 1000)
        return True


class SlowSTT:
    """Returns the scripted sentence 200 ms after EasyCat asks for a transcript."""

    async def start_stream(self) -> None:
        self.results: asyncio.Queue[STTEvent | None] = asyncio.Queue()

    async def send_audio(self, chunk: AudioChunk) -> None: ...

    async def commit_segment(self) -> bool:
        final = STTEvent(STTEventType.FINAL, USER_SAYS)
        asyncio.get_running_loop().call_later(STT_DELAY_S, self.results.put_nowait, final)
        return True

    async def end_stream(self) -> None:
        self.results.put_nowait(None)

    async def events(self):
        while (event := await self.results.get()) is not None:
            yield event


class SlowAgent:
    """Thinks for 350 ms, then streams its reply word by word."""

    async def on_user_turn(self, text: str):
        await asyncio.sleep(LLM_FIRST_TOKEN_S)
        for word in BOT_SAYS.split():
            yield word + " "
            await asyncio.sleep(0.02)


class SlowTTS(ScriptedTTS):
    """First audio after 120 ms, then 1.2 s of it four times faster than it plays."""

    async def synthesize(self, payload):
        await asyncio.sleep(TTS_FIRST_AUDIO_S)
        for _ in range(60):
            yield TTSEvent(TTSEventType.AUDIO, audio=FRAME)
            await asyncio.sleep(FRAME_MS / 1000 / 4)


def played_everything(records: list) -> bool:
    """EasyCat writes this metric last, just after ``bot_stopped_speaking``."""
    return any(record.name == "turn_total_latency_ms" for record in records)


async def record_one_turn(save_to: Path | None = None) -> list:
    """Run the session until the bot has finished, and return the journal's records."""
    session = create_session(
        EasyConfig(
            transport=Line(),
            vad=ScriptedVAD(start_chunk=13, stop_chunk=60),  # "speech" from 0.25 s to 1.2 s
            stt=SlowSTT(),
            agent=SlowAgent(),
            tts=SlowTTS(),
        )
    )
    finished = asyncio.Event()
    session.on(BotStoppedSpeaking, lambda _event: finished.set())
    async with session:
        # A turn that goes wrong may never get this far. Its journal is worth reading too.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(GIVE_UP_AFTER_S):
                await finished.wait()
                while not played_everything(session.journal.read()):  # noqa: ASYNC110
                    await asyncio.sleep(0.02)
    if save_to is not None:
        save_to.parent.mkdir(parents=True, exist_ok=True)
        session.export_debug_bundle(save_to, overwrite=True)
    return list(session.journal.read())


# What to show from each kind of record. Kinds that are missing here are only counted.
DETAIL = {
    "vad_start_speaking": lambda d: "",
    "turn_state_changed": lambda d: f"{d['from']} -> {d['to']} ({d['reason']})",
    "turn_started": lambda d: "",
    "vad_stop_speaking": lambda d: "",
    "stt_segment_commit_requested": lambda d: "transcribe what you have so far",
    "stt_final": lambda d: repr(d["text"]),
    "turn_ended": lambda d: "",
    "agent_request_started": lambda d: "",
    "agent_delta": lambda d: repr(d["text"]),
    "tts_payload_prepared": lambda d: repr(d["prepared_text"]),
    "bot_started_speaking": lambda d: "",
    "tts_audio": lambda d: f"{d['duration_ms']:.0f} ms of audio",
    "agent_final": lambda d: repr(d["text"]),
    "bot_stopped_speaking": lambda d: "",
    "turn_total_latency_ms": lambda d: f"{d['value']:.0f}, {d['from']} to {d['to']}",
}


def describe(records: list) -> dict:
    """Turn journal records into readable lines, one for each fact that matters here."""
    zero = next(r for r in records if r.name == "vad_stop_speaking").timing.mono_ns
    counts = collections.Counter(r.name for r in records)
    lines, seen = [], set()
    for record in records:
        if record.name not in DETAIL:
            continue
        if record.name in ("agent_delta", "tts_audio"):  # many per reply: show the first
            if record.name in seen:
                continue
            seen.add(record.name)
        ms = round((record.timing.mono_ns - zero) / 1e6)
        detail = DETAIL[record.name](record.data)
        lines.append(f"{ms:5d} ms  {record.name:<29}{detail}".rstrip())
    left_out = counts - collections.Counter(line.split()[2] for line in lines)
    return {
        "records": lines,
        "left_out": ", ".join(f"{count} {name}" for name, count in left_out.most_common()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one turn and print its journal as JSON.")
    parser.add_argument("--save", type=Path, metavar="PATH", help="also write a debug bundle")
    args = parser.parse_args()
    print(json.dumps(describe(asyncio.run(record_one_turn(args.save))), indent=2))


if __name__ == "__main__":
    main()
