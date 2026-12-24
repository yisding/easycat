"""Chapter 7 — Tools, mid-stream.

Chapter 6's pipeline with two tools the model can call:

- ``get_weather(city)`` takes about 1.5 seconds.
- ``set_timer(minutes)`` takes about 50 milliseconds.

If a tool has not answered after 300 ms, the bot says "Let me check." while it waits.

    uv run python docs/teaching/07-tools/main.py
    uv run python docs/teaching/07-tools/main.py --no-filler

``tool_timeline_probe.py --draw`` shows the same turns without a key or microphone.

Dependencies:
    uv sync --extra quickstart --extra deepgram --group dev
    export OPENAI_API_KEY=...
    export DEEPGRAM_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import asyncio
import collections
import json
import os
import random
import sys
import time
import types
from contextlib import AsyncExitStack
from pathlib import Path
from typing import NamedTuple

from openai import AsyncOpenAI

from easycat import LocalTransportConfig
from easycat.audio_format import PCM16_MONO_24K, AudioChunk
from easycat.debug.export import export_debug_bundle
from easycat.events import (
    EventBus,
    STTEventType,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
from easycat.runtime.capabilities import close_if_supported
from easycat.session import split_at_sentence_boundaries
from easycat.strip_markdown import strip_markdown
from easycat.stt.factory import STTProviderConfig, create_stt_provider
from easycat.transports.local import LocalTransport
from easycat.tts.factory import TTSProviderConfig, create_tts_provider
from easycat.tts.input import TTSInput
from easycat.vad import VADConfig
from easycat.vad.factory import create_vad

END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
MODEL = "gpt-5.6-luna"
RUNS_DIR = Path(__file__).parent / "runs"
NO_FILLER = "--no-filler" in sys.argv
SESSION_ID = f"ch07-{'no-filler' if NO_FILLER else 'tools'}-{int(time.time())}"

FILLER = "Let me check."  # under a second of speech
FILLER_AFTER_S = None if NO_FILLER else 0.3  # None: wait for the tool, however long
TOOL_TIMEOUT_S = 8.0  # then stop waiting and say so
MAX_TOOL_ROUNDS = 3  # after this many, the model has to answer

# ── Demo tools ────────────────────────────────────────────────────


async def get_weather(city: str) -> str:
    await asyncio.sleep(1.5)
    return f"{city}: {random.choice(['sunny', 'cloudy', 'rainy'])}, 17 degrees Celsius."


async def set_timer(minutes: int) -> str:
    await asyncio.sleep(0.05)
    return f"Timer set for {minutes} minutes."


TOOL_IMPLS = {"get_weather": get_weather, "set_timer": set_timer}
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the current weather for a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_timer",
            "description": "Set a timer for a number of minutes.",
            "parameters": {
                "type": "object",
                "properties": {"minutes": {"type": "integer"}},
                "required": ["minutes"],
            },
        },
    },
]


class Speech(NamedTuple):
    """One piece of text for the voice, and where it came from."""

    text: str
    llm_pass: int  # which model call it belongs to
    kind: str = "reply"  # "filler" for the line that covers a slow tool
    tool_call_id: str | None = None


class MiniTurnDetector:
    """Same as chapter 4."""

    def __init__(
        self,
        vad,
        preroll_frames: int = PREROLL_FRAMES,
        silence_wait_ms: int = END_SILENCE_MS,
    ) -> None:
        self._vad = vad
        self._preroll: collections.deque[AudioChunk] = collections.deque(maxlen=preroll_frames)
        self._silence_wait_ms = silence_wait_ms
        self._speaking = False

    async def frames(self, audio_iter):
        async for chunk in audio_iter:
            vad_events = [ev async for ev in self._vad.process(chunk)]
            for ev in vad_events:
                if isinstance(ev, VADStartSpeaking):
                    self._speaking = True
                    yield "speech_started", None
                    while self._preroll:
                        yield "frame", self._preroll.popleft()
                elif isinstance(ev, VADStopSpeaking):
                    self._speaking = False
                    # VAD speaks up only after the wait, so the user's last
                    # sound was that long ago.
                    yield "speech_ended", time.monotonic() - self._silence_wait_ms / 1000
            if self._speaking:
                yield "frame", chunk
            else:
                self._preroll.append(chunk)


async def say(speech_queue: asyncio.Queue[Speech | None], text: str, llm_pass: int) -> None:
    """Queue model text for the voice, unless nothing speakable is left of it."""
    spoken = strip_markdown(text).strip()
    if spoken:
        await speech_queue.put(Speech(spoken, llm_pass))


async def stream_one_pass(
    client: AsyncOpenAI,
    messages: list[dict],
    speech_queue: asyncio.Queue[Speech | None],
    llm_pass: int,
) -> tuple[str, list[dict]]:
    """Make one model call. Speak its text as it arrives and collect its tool calls."""
    stream = await client.chat.completions.create(
        model=MODEL,
        reasoning_effort="none",
        messages=messages,
        tools=TOOLS,
        # On the last pass the model may only talk, so a turn always ends in speech.
        tool_choice="none" if llm_pass > MAX_TOOL_ROUNDS else "auto",
        stream=True,
    )
    said = buffer = ""
    calls: dict[int, dict] = {}
    async for chunk in stream:
        delta = chunk.choices[0].delta
        if delta.content:
            said += delta.content
            ready, buffer = split_at_sentence_boundaries(buffer + delta.content)
            await say(speech_queue, ready, llm_pass)
        # A tool call arrives in pieces: the id and name first, then the
        # arguments a few characters at a time. ``index`` says which call.
        for piece in delta.tool_calls or []:
            call = calls.setdefault(piece.index, {"id": "", "name": "", "arguments": ""})
            call["id"] += piece.id or ""
            call["name"] += piece.function.name or ""
            call["arguments"] += piece.function.arguments or ""
    await say(speech_queue, buffer, llm_pass)
    return said, list(calls.values())


async def call_tool(call: dict, journal: InMemoryRingBuffer) -> str:
    """Run one tool. Whatever goes wrong comes back as text the model can explain."""
    started_t = time.monotonic()
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="tool.call.started",
        session_id=SESSION_ID,
        data={
            "stage": "tool",
            "name": call["name"],
            "tool_call_id": call["id"],
            "args": call["arguments"],
            "t_ms": started_t * 1000,
        },
    )
    error = None
    try:
        arguments = json.loads(call["arguments"] or "{}")
        async with asyncio.timeout(TOOL_TIMEOUT_S):
            result = str(await TOOL_IMPLS[call["name"]](**arguments))
    except Exception as exc:  # noqa: BLE001 - unknown tool, bad arguments, crash, timeout
        error = f"{type(exc).__name__}: {exc}"
        result = "This tool did not work. Tell the user you could not do it."
    elapsed_ms = (time.monotonic() - started_t) * 1000
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="tool.call.result",
        session_id=SESSION_ID,
        data={
            "stage": "tool",
            "name": call["name"],
            "tool_call_id": call["id"],
            "elapsed_ms": elapsed_ms,
            "t_ms": started_t * 1000 + elapsed_ms,
            "result": result,
            "error": error,
        },
    )
    print(f"  tool: {call['name']}({call['arguments']}) took {elapsed_ms:.0f} ms")
    return result


async def run_tools(
    calls: list[dict],
    speech_queue: asyncio.Queue[Speech | None],
    journal: InMemoryRingBuffer,
    llm_pass: int,
    already_talking: bool,
) -> list[dict]:
    """Run one round of tools side by side. If they are slow, say so once."""
    async with asyncio.TaskGroup() as tasks:
        running = [tasks.create_task(call_tool(call, journal)) for call in calls]
        _, unfinished = await asyncio.wait(running, timeout=FILLER_AFTER_S)
        if unfinished and not already_talking:
            waiting_for = next(
                call["id"] for call, task in zip(calls, running, strict=True) if task in unfinished
            )
            await speech_queue.put(Speech(FILLER, llm_pass, "filler", waiting_for))
    return [
        {"role": "tool", "tool_call_id": call["id"], "content": task.result()}
        for call, task in zip(calls, running, strict=True)
    ]


async def run_agent_streaming(
    client: AsyncOpenAI,
    user_text: str,
    speech_queue: asyncio.Queue[Speech | None],
    journal: InMemoryRingBuffer,
) -> int:
    """Ask the model, run any tools it wants, ask again. Return the number of passes."""
    messages: list[dict] = [
        {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
        {"role": "user", "content": user_text},
    ]
    llm_pass = 0
    calls: list[dict] | None = None
    while calls is None or calls:
        llm_pass += 1
        start_t = time.monotonic()
        said, calls = await stream_one_pass(client, messages, speech_queue, llm_pass)
        end_t = time.monotonic()
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="stage.agent.execute",
            session_id=SESSION_ID,
            data={
                "stage": "agent",
                "llm_pass": llm_pass,
                "start_ms": start_t * 1000,
                "end_ms": end_t * 1000,
                "elapsed_ms": (end_t - start_t) * 1000,
                "tools_requested": [call["name"] for call in calls],
            },
        )
        if calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": said or None,
                    "tool_calls": [
                        {
                            "id": call["id"],
                            "type": "function",
                            "function": {"name": call["name"], "arguments": call["arguments"]},
                        }
                        for call in calls
                    ],
                }
            )
            messages += await run_tools(
                calls, speech_queue, journal, llm_pass, already_talking=bool(said.strip())
            )
    await speech_queue.put(None)  # tells the drain there is nothing more to say
    return llm_pass


async def drain_speech_to_speaker(
    tts, transport, speech_queue: asyncio.Queue[Speech | None], journal: InMemoryRingBuffer
) -> tuple[dict[int | str, float], int, int]:
    """Chapter 6's drain. It also notes when each pass, or a filler, was first heard."""
    first_audio: dict[int | str, float] = {}
    accepted_chunks = rejected_chunks = 0
    while True:
        speech = await speech_queue.get()
        if speech is None:
            break

        source = "filler" if speech.kind == "filler" else speech.llm_pass
        synth_start = time.monotonic()
        audio_start: float | None = None
        audio_ms = 0.0
        sentence_accepted = sentence_rejected = 0
        async for event in tts.synthesize(TTSInput(text=speech.text)):
            if event.type == TTSEventType.AUDIO and event.audio is not None:
                accepted = await transport.send_audio(event.audio)
                if accepted:
                    accepted_chunks += 1
                    sentence_accepted += 1
                    audio_ms += event.audio.duration_ms
                    audio_start = audio_start or time.monotonic()
                    if not first_audio:
                        journal.append(
                            kind=JournalRecordKind.EVENT,
                            name="tts.first_audio",
                            session_id=SESSION_ID,
                            data={
                                "stage": "tts",
                                "kind": speech.kind,
                                "tool_call_id": speech.tool_call_id,
                                "t_ms": audio_start * 1000,
                            },
                        )
                    first_audio.setdefault(source, audio_start)
                else:
                    rejected_chunks += 1
                    sentence_rejected += 1
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="stage.tts.execute",
            session_id=SESSION_ID,
            data={
                "stage": "tts",
                "kind": speech.kind,
                "llm_pass": speech.llm_pass,
                "tool_call_id": speech.tool_call_id,
                "start_ms": synth_start * 1000,
                "first_audio_ms": None if audio_start is None else audio_start * 1000,
                "audio_ms": audio_ms,
                "elapsed_ms": (time.monotonic() - synth_start) * 1000,
                "accepted_chunks": sentence_accepted,
                "rejected_chunks": sentence_rejected,
                "text": speech.text,
            },
        )
    return first_audio, accepted_chunks, rejected_chunks


async def run_turn(
    transport, stt, client, tts, journal, estimated_speech_end_t: float | None = None
) -> None:
    """Finish the transcript, then run the agent and the voice at the same time."""
    # A turn can yield several FINAL segments; join them (as chapter 4
    # does) and stamp the gap start at the last one.
    finals: list[str] = []
    stt_final_t = None
    async for event in stt.events():
        if event.type == STTEventType.FINAL:
            if event.text.strip():
                finals.append(" ".join(event.text.split()))
            stt_final_t = time.monotonic()
    final_text = " ".join(finals)

    if not final_text.strip() or stt_final_t is None:
        return

    journal.append(
        kind=JournalRecordKind.EVENT,
        name="stt.final",
        session_id=SESSION_ID,
        data={"stage": "stt", "text": final_text, "t_ms": stt_final_t * 1000},
    )
    print(f"  user: {final_text!r}")
    speech_queue: asyncio.Queue[Speech | None] = asyncio.Queue()
    async with asyncio.TaskGroup() as tasks:
        agent = tasks.create_task(run_agent_streaming(client, final_text, speech_queue, journal))
        drain = tasks.create_task(drain_speech_to_speaker(tts, transport, speech_queue, journal))
    first_audio, accepted_chunks, rejected_chunks = drain.result()
    reply_enqueue_gap = (time.monotonic() - stt_final_t) * 1000
    first_audio_t = min(first_audio.values(), default=None)
    total_gap = None if first_audio_t is None else (first_audio_t - stt_final_t) * 1000
    # The answer is whatever the last model call said. A filler or a "let me look" from
    # an earlier call breaks the silence, but it does not tell the user anything.
    answer_t = first_audio.get(agent.result())
    answer_gap = None if answer_t is None else (answer_t - stt_final_t) * 1000
    speech_end_to_stt_final = (
        None if estimated_speech_end_t is None else (stt_final_t - estimated_speech_end_t) * 1000
    )
    v2v_gap = (
        None
        if first_audio_t is None or estimated_speech_end_t is None
        else (first_audio_t - estimated_speech_end_t) * 1000
    )
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="turn.gap",
        session_id=SESSION_ID,
        data={
            "stage": "turn",
            "total_gap_ms": total_gap,
            "answer_gap_ms": answer_gap,
            "estimated_speech_end_to_first_audio_ms": v2v_gap,
            "estimated_speech_end_to_stt_final_ms": speech_end_to_stt_final,
            "reply_enqueue_gap_ms": reply_enqueue_gap,
            "tts_accepted_chunks": accepted_chunks,
            "tts_rejected_chunks": rejected_chunks,
            "text": final_text,
        },
    )
    if total_gap is None:
        if accepted_chunks:
            print("  (turn gap unavailable — accepted TTS audio had no timestamp)")
        elif rejected_chunks:
            print(
                f"  (turn gap unavailable — transport rejected all {rejected_chunks} TTS chunks)"
            )
        else:
            print("  (turn gap unavailable — TTS produced no audio)")
    else:
        print(f"  (turn gap: {total_gap:.0f} ms — STT final → first audio accepted)")
        if answer_gap is not None and answer_gap > total_gap:
            print(f"  (answer gap: {answer_gap:.0f} ms — STT final → first audio of the answer)")
        if v2v_gap is not None:
            print(f"  (voice-to-voice gap: {v2v_gap:.0f} ms — your last sound → first audio)")


async def collect_turns(transport, detector, stt_factory, client, tts, journal) -> None:
    """Stream turns and close every per-turn STT, including on cancellation."""
    stt = None
    try:
        async for tag, chunk in detector.frames(transport.receive_audio()):
            if tag == "speech_started":
                if stt is None:
                    stt = stt_factory()
                    await stt.start_stream()
            elif tag == "frame" and stt is not None:
                await stt.send_audio(chunk)
            elif tag == "speech_ended" and stt is not None:
                active_stt = stt
                try:
                    await active_stt.end_stream()
                    # Nobody reads the microphone until this returns.
                    await run_turn(
                        transport,
                        active_stt,
                        client,
                        tts,
                        journal,
                        estimated_speech_end_t=chunk,
                    )
                finally:
                    stt = None
                    await close_if_supported(active_stt)
    finally:
        if stt is not None:
            try:
                await stt.end_stream()
            finally:
                await close_if_supported(stt)


def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
    """Save the journal. Called from ``finally``: a failed run is the one to read."""
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{session_id}.bundle"
    export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
    print(f"\nWrote bundle → {path}")


async def main() -> None:
    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
        raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")

    journal = InMemoryRingBuffer(capacity=10_000)
    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

    def stt_factory():
        return create_stt_provider(
            STTProviderConfig(
                provider="deepgram",
                api_key=os.environ["DEEPGRAM_API_KEY"],
                params={"sample_rate": 24000, "event_bus": EventBus()},
            )
        )

    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
    try:
        async with AsyncExitStack() as resources:
            resources.push_async_callback(transport.disconnect)
            await transport.connect()

            vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
            resources.push_async_callback(close_if_supported, vad)
            detector = MiniTurnDetector(vad)

            client = AsyncOpenAI()
            resources.push_async_callback(close_if_supported, client)

            # One TTS provider for the whole call. Opening a new connection for
            # every reply would add its set-up time to every silence.
            tts = create_tts_provider(
                TTSProviderConfig(provider="openai", api_key=os.environ["OPENAI_API_KEY"])
            )
            resources.push_async_callback(close_if_supported, tts)

            print('Ask "What is the weather in Tokyo?" or "Set a five minute timer."\n')
            try:
                await collect_turns(transport, detector, stt_factory, client, tts, journal)
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
    finally:
        write_bundle(journal, SESSION_ID)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
