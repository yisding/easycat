"""Chapter 6 — Streaming agent + sentence-boundary TTS.

Chapter 5 waited for the whole reply before it spoke. This version reads the
reply as the model writes it and hands each sentence to the voice as soon as it is
complete, so a long answer starts playing while the model is still writing it.

    uv run python docs/teaching/06-streaming-agent/main.py

``overlap_probe.py --draw`` shows the overlap without a key or microphone, and
``measure_start.py`` measures it in the bundle this script saves.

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

END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
MODEL = "gpt-5.6-luna"
RUNS_DIR = Path(__file__).parent / "runs"
SESSION_ID = f"ch06-streaming-{int(time.time())}"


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


async def stream_sentences_to_tts(
    client: AsyncOpenAI,
    user_text: str,
    sentence_queue: asyncio.Queue[str | None],
    journal: InMemoryRingBuffer,
) -> None:
    """Read the reply as the model writes it; queue each sentence once complete."""
    stream = await client.chat.completions.create(
        model=MODEL,
        reasoning_effort="none",
        messages=[
            {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
            {"role": "user", "content": user_text},
        ],
        stream=True,
    )

    buffer = ""
    first_token_t: float | None = None
    async for chunk in stream:
        delta = chunk.choices[0].delta.content or ""
        if not delta:
            continue
        if first_token_t is None:
            first_token_t = time.monotonic()
            journal.append(
                kind=JournalRecordKind.EVENT,
                name="agent.first_token",
                session_id=SESSION_ID,
                data={"stage": "agent", "t_ms": first_token_t * 1000},
            )
        buffer += delta

        # ``ready`` holds any complete sentences at the front of the buffer.
        # The unfinished rest stays in ``buffer`` until more text arrives.
        ready, buffer = split_at_sentence_boundaries(buffer)
        if ready.strip():
            spoken = strip_markdown(ready).strip()
            if spoken:
                await sentence_queue.put(spoken)
                journal.append(
                    kind=JournalRecordKind.EVENT,
                    name="agent.sentence",
                    session_id=SESSION_ID,
                    data={"stage": "agent", "text": spoken, "t_ms": time.monotonic() * 1000},
                )

    # The model may stop without a final full stop. Say what is left.
    if buffer.strip():
        spoken = strip_markdown(buffer).strip()
        if spoken:
            await sentence_queue.put(spoken)
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="agent.done",
        session_id=SESSION_ID,
        data={"stage": "agent", "t_ms": time.monotonic() * 1000},
    )
    await sentence_queue.put(None)  # tells the drain there is nothing more to say


async def drain_sentences_to_speaker(
    tts, transport, sentence_queue: asyncio.Queue[str | None], journal: InMemoryRingBuffer
) -> tuple[float | None, int, int]:
    """Synthesise one sentence at a time and pass its audio to the speaker.

    ``transport.send_audio`` puts a chunk in the playback queue and returns
    at once. So this loop finishes *making* sentence 1 long before sentence 1
    has finished *playing*, and starts on sentence 2 in the meantime.
    """
    first_audio_t: float | None = None
    accepted_chunks = rejected_chunks = 0
    while True:
        sentence = await sentence_queue.get()
        if sentence is None:
            break

        synth_start = time.monotonic()
        sentence_accepted = sentence_rejected = 0
        async for event in tts.synthesize(TTSInput(text=sentence)):
            if event.type == TTSEventType.AUDIO and event.audio is not None:
                accepted = await transport.send_audio(event.audio)
                if accepted:
                    accepted_chunks += 1
                    sentence_accepted += 1
                    if first_audio_t is None:
                        first_audio_t = time.monotonic()
                        journal.append(
                            kind=JournalRecordKind.EVENT,
                            name="tts.first_audio",
                            session_id=SESSION_ID,
                            data={"stage": "tts", "t_ms": first_audio_t * 1000},
                        )
                else:
                    rejected_chunks += 1
                    sentence_rejected += 1
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="stage.tts.execute",
            session_id=SESSION_ID,
            data={
                "stage": "tts",
                "start_ms": synth_start * 1000,
                "end_ms": time.monotonic() * 1000,
                "elapsed_ms": (time.monotonic() - synth_start) * 1000,
                "accepted_chunks": sentence_accepted,
                "rejected_chunks": sentence_rejected,
                "text": sentence,
            },
        )
    return first_audio_t, accepted_chunks, rejected_chunks


async def run_turn(
    transport, stt, client, tts, journal, estimated_speech_end_t: float | None = None
) -> None:
    """Finish the transcript, then write and speak the reply at the same time."""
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
    sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
    # Two tasks, one queue between them. If the model fails half-way, the
    # TaskGroup also stops the drain, which would otherwise wait forever.
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(stream_sentences_to_tts(client, final_text, sentence_queue, journal))
        drain = tasks.create_task(
            drain_sentences_to_speaker(tts, transport, sentence_queue, journal)
        )
    first_audio_t, accepted_chunks, rejected_chunks = drain.result()
    reply_enqueue_gap = (time.monotonic() - stt_final_t) * 1000
    total_gap = None if first_audio_t is None else (first_audio_t - stt_final_t) * 1000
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

            print("Ask for something that takes a few sentences. Ctrl-C to stop.\n")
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
