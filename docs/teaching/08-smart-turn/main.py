"""Chapter 8 — Smart-turn.

Chapter 6's bot with a second opinion on silence. After a short pause it asks a small
model whether the user sounds finished, and answers at once if the model says yes.

    uv run python docs/teaching/08-smart-turn/main.py --backend vad    # silence only
    uv run python docs/teaching/08-smart-turn/main.py --backend smart  # ask the model

``listen.py`` shows the model's verdicts with only a microphone, and
``endpoint_wait_probe.py --table`` compares the two rules without one.

Dependencies:
    uv sync --extra quickstart --extra deepgram --group dev     # includes smart-turn
    export OPENAI_API_KEY=...
    export DEEPGRAM_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import os
import time
import types
from contextlib import AsyncExitStack
from pathlib import Path

from openai import AsyncOpenAI

from easycat import LocalTransportConfig, SmartTurnConfig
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
from easycat.smart_turn import create_smart_turn
from easycat.strip_markdown import strip_markdown
from easycat.stt.factory import STTProviderConfig, create_stt_provider
from easycat.transports.local import LocalTransport
from easycat.tts.factory import TTSProviderConfig, create_tts_provider
from easycat.tts.input import TTSInput
from easycat.vad import VADConfig
from easycat.vad.factory import create_vad

PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
MODEL = "gpt-5.6-luna"
RUNS_DIR = Path(__file__).parent / "runs"
SESSION_ID = f"ch08-smart-turn-{int(time.time())}"

VAD_BASELINE_SILENCE_MS = 800  # --backend vad: this much quiet ends the turn
SMART_EARLY_SILENCE_MS = 200  # --backend smart: ask the model after this much
SMART_FALLBACK_MS = 800  # model said "not done": wait this much longer, then give up
SMART_THRESHOLD = 0.5  # "done" means a probability above this


class MiniTurnDetector:
    """Chapter 4's detector with a third state between speaking and done.

    Without ``smart_turn``, a pause of ``silence_wait_ms`` ends the turn. With it, the
    pause only asks the question. "Done" ends the turn now. "Not done" makes the turn
    ``pending``: more speech carries on with the same turn, and ``fallback_ms`` of
    further quiet ends it anyway.
    """

    def __init__(
        self,
        vad,
        preroll_frames: int = PREROLL_FRAMES,
        silence_wait_ms: int = VAD_BASELINE_SILENCE_MS,
        *,
        smart_turn=None,
        threshold: float = SMART_THRESHOLD,
        fallback_ms: int = SMART_FALLBACK_MS,
        journal: InMemoryRingBuffer | None = None,
    ) -> None:
        self._vad = vad
        self._preroll: collections.deque[AudioChunk] = collections.deque(maxlen=preroll_frames)
        self._silence_wait_ms = silence_wait_ms
        self._smart = smart_turn
        self._threshold = threshold
        self._fallback_ms = fallback_ms
        self._journal = journal
        self._state = "idle"  # idle | speaking | pending
        self._turn_audio: list[AudioChunk] = []  # what the model gets to hear
        self._speech_end_t = 0.0  # estimate of the user's last sound
        self._pending_since = 0.0
        self._inference_ms: float | None = None

    async def frames(self, audio_iter):
        async for chunk in audio_iter:
            vad_events = [ev async for ev in self._vad.process(chunk)]
            for ev in vad_events:
                if isinstance(ev, VADStartSpeaking):
                    if self._state == "idle":
                        yield "speech_started", None
                        while self._preroll:
                            self._turn_audio.append(self._preroll.popleft())
                            yield "frame", self._turn_audio[-1]
                    # From "pending", the user was only thinking: same turn, carry on.
                    self._state = "speaking"
                elif isinstance(ev, VADStopSpeaking) and self._state == "speaking":
                    # VAD speaks up only after the wait, so the user's last
                    # sound was that long ago.
                    self._speech_end_t = time.monotonic() - self._silence_wait_ms / 1000
                    if await self._classify():
                        yield "speech_ended", self._end_turn("smart_turn")
                    else:
                        self._state = "pending"
                        self._pending_since = time.monotonic()

            if self._state == "pending" and self._pending_ms() >= self._fallback_ms:
                yield "speech_ended", self._end_turn("fallback")

            if self._state == "idle":
                self._preroll.append(chunk)
            else:
                self._turn_audio.append(chunk)
                yield "frame", chunk

    async def _classify(self) -> bool:
        """Ask the model about the whole turn so far. True means the turn is over."""
        if self._smart is None:
            return True  # no second opinion: the silence was the decision
        asked_t = time.monotonic()
        result = await self._smart.detect(self._turn_audio)
        self._inference_ms = (time.monotonic() - asked_t) * 1000
        confirmed = result.probability > self._threshold
        verdict = "done" if confirmed else "not done, keep listening"
        print(f"  smart-turn: {result.probability:.2f} → {verdict} ({self._inference_ms:.0f} ms)")
        if self._journal is not None:
            self._journal.append(
                kind=JournalRecordKind.EVENT,
                name="smart_turn.classify",
                session_id=SESSION_ID,
                data={
                    "stage": "turn",
                    "probability": result.probability,
                    "prediction": result.prediction,
                    "confirmed": confirmed,
                    "inference_ms": self._inference_ms,
                },
            )
        return confirmed

    def _pending_ms(self) -> float:
        return (time.monotonic() - self._pending_since) * 1000

    def _end_turn(self, reason: str) -> float:
        """Record how the wait added up, reset, and return when the user stopped."""
        now = time.monotonic()
        if self._journal is not None:
            self._journal.append(
                kind=JournalRecordKind.EVENT,
                name="turn.endpoint_commit",
                session_id=SESSION_ID,
                data={
                    "stage": "turn",
                    "mode": "vad" if self._smart is None else "smart",
                    "reason": "vad_timeout" if self._smart is None else reason,
                    "silence_wait_ms": self._silence_wait_ms,
                    "classification_inference_ms": self._inference_ms,
                    "pending_wait_ms": self._pending_ms() if self._state == "pending" else 0.0,
                    "estimated_speech_end_ms": self._speech_end_t * 1000,
                    "committed_at_ms": now * 1000,
                    "endpoint_wait_ms": (now - self._speech_end_t) * 1000,
                },
            )
        self._state = "idle"
        self._turn_audio = []
        return self._speech_end_t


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


async def load_smart_turn():
    """Load the model and run it once, so the first real turn is not the slow one."""
    smart_turn = create_smart_turn(SmartTurnConfig(enabled=True, threshold=SMART_THRESHOLD))
    await smart_turn.warmup()
    return smart_turn


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--backend",
        choices=("vad", "smart"),
        default="smart",
        help="vad: a long silence ends the turn. smart: a short one, if the model agrees.",
    )
    args = ap.parse_args()

    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
        raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")

    silence_ms = SMART_EARLY_SILENCE_MS if args.backend == "smart" else VAD_BASELINE_SILENCE_MS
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
    print(f"Backend: {args.backend}. The VAD reports a pause after {silence_ms} ms of quiet.")

    # Load the model while the microphone is still closed.
    smart_turn = await load_smart_turn() if args.backend == "smart" else None
    try:
        async with AsyncExitStack() as resources:
            resources.push_async_callback(transport.disconnect)
            await transport.connect()

            vad = create_vad(VADConfig(min_silence_duration_ms=silence_ms))
            resources.push_async_callback(close_if_supported, vad)
            detector = MiniTurnDetector(
                vad, silence_wait_ms=silence_ms, smart_turn=smart_turn, journal=journal
            )

            client = AsyncOpenAI()
            resources.push_async_callback(close_if_supported, client)

            # One TTS provider for the whole call. Opening a new connection for
            # every reply would add its set-up time to every silence.
            tts = create_tts_provider(
                TTSProviderConfig(provider="openai", api_key=os.environ["OPENAI_API_KEY"])
            )
            resources.push_async_callback(close_if_supported, tts)

            print("Talk, and try stopping mid-sentence to think. Ctrl-C to stop.\n")
            try:
                await collect_turns(transport, detector, stt_factory, client, tts, journal)
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
    finally:
        write_bundle(journal, f"{SESSION_ID}-{args.backend}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
