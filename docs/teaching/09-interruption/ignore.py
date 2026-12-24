"""Chapter 9a: the bot hears you interrupt and carries on.

    uv run python docs/teaching/09-interruption/ignore.py

The change from the earlier chapters is that the reply runs in a background task,
so the microphone is read for the whole call, also while the bot speaks. Your
speech is noticed and written to the journal. Then this version ignores it, which
gives you something to compare ``cancel.py`` and ``estimate.py`` with.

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
import os
import time
import types
from contextlib import AsyncExitStack
from pathlib import Path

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

MODEL = "gpt-5.6-luna"
SYSTEM_PROMPT = (
    "You are talking out loud with someone. Answer in about six plain spoken sentences. "
    "No lists, no markdown."
)
END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
RUNS_DIR = Path(__file__).parent / "runs"
SESSION_ID = f"ch09a-ignore-{int(time.time())}"

MAX_QUEUED_MS = 2_000  # stop sending while this much audio is waiting to play
PLAYOUT_POLL_S = 0.02
PLAYOUT_MARGIN_S = 0.5


# ── Listening ─────────────────────────────────────────────────────


class MiniTurnDetector:
    """Unchanged from chapter 4."""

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


async def mic_producer(detector, transport, queue: asyncio.Queue) -> None:
    """Listen for the whole call, also while the bot is talking."""
    async for tag, chunk in detector.frames(transport.receive_audio()):
        await queue.put((tag, chunk))


async def finish_stt_turn(stt) -> str:
    """End one STT stream and join its final segments."""
    try:
        await stt.end_stream()
        finals: list[str] = []
        async for event in stt.events():
            if event.type == STTEventType.FINAL and event.text.strip():
                finals.append(" ".join(event.text.split()))
        return " ".join(finals)
    finally:
        await close_if_supported(stt)


# ── Speaking ──────────────────────────────────────────────────────


async def run_agent(client, messages, sentence_queue) -> str:
    """Stream the reply, pass it on one sentence at a time, return all of it."""
    stream = await client.chat.completions.create(
        model=MODEL,
        reasoning_effort="none",
        messages=messages,
        stream=True,
    )
    written = buffer = ""
    async for chunk in stream:
        delta = chunk.choices[0].delta.content or ""
        if not delta:
            continue
        written += delta
        buffer += delta
        ready, buffer = split_at_sentence_boundaries(buffer)
        if ready.strip():
            spoken = strip_markdown(ready).strip()
            if spoken:
                await sentence_queue.put(spoken)
    if buffer.strip():
        spoken = strip_markdown(buffer).strip()
        if spoken:
            await sentence_queue.put(spoken)
    await sentence_queue.put(None)
    return written


async def wait_for_room(transport) -> None:
    """Hold the next piece back while plenty of audio is still waiting to play.

    TTS makes speech several times faster than it plays. LocalTransport keeps ten
    seconds and drops the rest, so a long reply sent at full speed loses its end.
    """
    queued_ms = transport.pending_playout_ms()
    while queued_ms > MAX_QUEUED_MS:
        await asyncio.sleep(PLAYOUT_POLL_S)
        queued_ms = transport.pending_playout_ms()


async def drain_to_speaker(tts, transport, sentence_queue, journal) -> None:
    """Synthesise sentence by sentence and send the audio to the speaker."""
    while True:
        text = await sentence_queue.get()
        if text is None:
            break
        async for event in tts.synthesize(TTSInput(text=text)):
            if event.type == TTSEventType.AUDIO and event.audio is not None:
                await wait_for_room(transport)
                await transport.send_audio(event.audio)
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="stage.tts.execute",
            session_id=SESSION_ID,
            data={"stage": "tts", "text": text},
        )


async def wait_for_playout(transport) -> None:
    """Return when the speaker has played what we queued.

    The deadline is for a scrap of audio too short to start playback; it is
    thrown away so it cannot turn up at the start of the next reply.
    """
    deadline = time.monotonic() + transport.pending_playout_ms() / 1000 + PLAYOUT_MARGIN_S
    while transport.pending_playout_ms() > 0:
        if time.monotonic() > deadline:
            await transport.clear_audio()
            return
        await asyncio.sleep(PLAYOUT_POLL_S)


def start_reply(client, tts, transport, journal, history) -> asyncio.Task:
    """Start answering without waiting for it, so the coordinator keeps listening."""

    async def speak() -> None:
        sentences: asyncio.Queue = asyncio.Queue()
        async with asyncio.TaskGroup() as tasks:
            agent = tasks.create_task(run_agent(client, list(history), sentences))
            tasks.create_task(drain_to_speaker(tts, transport, sentences, journal))
        await wait_for_playout(transport)
        # Nothing cut the reply short, so the user sat through all of it.
        history.append({"role": "assistant", "content": agent.result()})
        print(f"  history, bot: {agent.result()!r}")

    return asyncio.create_task(speak())


async def observe_bot_task(bot_task: asyncio.Task, journal) -> None:
    """Wait for a background reply to end and report it if it failed."""
    (result,) = await asyncio.gather(bot_task, return_exceptions=True)
    if isinstance(result, Exception):
        print(f"  reply failed: {result!r}")
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="bot_task.error",
            session_id=SESSION_ID,
            data={"stage": "coordinator", "error": repr(result)},
        )


# ── Interrupting, or not ──────────────────────────────────────────


async def route_ignored_event(tag: str, reply: asyncio.Task | None, journal):
    """Swallow whatever the user says during a reply. Returns ``(reply, consumed)``."""
    if reply is None:
        return None, False
    if reply.done():
        await observe_bot_task(reply, journal)
        return None, False
    if tag == "speech_started":
        print("  (you spoke, the bot carries on)")
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="user.barge_in.ignored",
            session_id=SESSION_ID,
            data={"stage": "vad", "t_ms": time.monotonic() * 1000},
        )
    return reply, True


async def shutdown_coordinator(stt, reply: asyncio.Task | None, journal) -> None:
    """Close whatever is still open when the program ends."""
    try:
        if stt is not None:
            try:
                await stt.end_stream()
            finally:
                await close_if_supported(stt)
    finally:
        if reply is not None:
            reply.cancel()
            await observe_bot_task(reply, journal)


async def coordinator(mic_queue, stt_factory, client, tts, transport, journal) -> None:
    """Turn microphone events into turns and replies."""
    history: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    stt = None
    reply: asyncio.Task | None = None

    try:
        while True:
            tag, chunk = await mic_queue.get()

            reply, consumed = await route_ignored_event(tag, reply, journal)
            if consumed:
                continue

            if tag == "speech_started":
                if stt is None:
                    stt = stt_factory()
                    await stt.start_stream()
            elif tag == "frame" and stt is not None:
                await stt.send_audio(chunk)
            elif tag == "speech_ended" and stt is not None:
                active_stt = stt
                stt = None
                final_text = await finish_stt_turn(active_stt)
                if not final_text:
                    continue
                print(f"  user: {final_text!r}")
                history.append({"role": "user", "content": final_text})
                reply = start_reply(client, tts, transport, journal, history)
    finally:
        await shutdown_coordinator(stt, reply, journal)


def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
    """Save the journal. Called from ``finally``: a failed run is the one to read."""
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{session_id}.bundle"
    export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
    print(f"\nWrote bundle → {path}")


async def main() -> None:
    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
        raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")

    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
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

    try:
        async with AsyncExitStack() as resources:
            resources.push_async_callback(transport.disconnect)
            await transport.connect()

            vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
            resources.push_async_callback(close_if_supported, vad)
            detector = MiniTurnDetector(vad)

            client = AsyncOpenAI()
            resources.push_async_callback(close_if_supported, client)
            tts = create_tts_provider(
                TTSProviderConfig(provider="openai", api_key=os.environ["OPENAI_API_KEY"])
            )
            resources.push_async_callback(close_if_supported, tts)

            print("Ask something, then try to interrupt the answer. Ctrl-C to stop.\n")

            mic_queue: asyncio.Queue = asyncio.Queue()
            try:
                await asyncio.gather(
                    mic_producer(detector, transport, mic_queue),
                    coordinator(mic_queue, stt_factory, client, tts, transport, journal),
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
    finally:
        write_bundle(journal, SESSION_ID)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
