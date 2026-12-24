"""Chapter 5 — The blocking agent.

Chapter 4's pipeline with a language model where the parrot was. It waits for
the model's whole answer before it makes a sound, so the longer the answer, the
longer the silence. After each turn it draws where that silence went.

    uv run python docs/teaching/05-blocking-agent/main.py

``gap_decomposition_probe.py`` shows the same drawing without a key or microphone.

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
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.recipes import speak
from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
from easycat.runtime.capabilities import close_if_supported
from easycat.stt.factory import STTProviderConfig, create_stt_provider
from easycat.transports.local import LocalTransport
from easycat.tts.factory import TTSProviderConfig, create_tts_provider
from easycat.vad import VADConfig
from easycat.vad.factory import create_vad

END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
MODEL = "gpt-5.6-luna"
RUNS_DIR = Path(__file__).parent / "runs"
SESSION_ID = f"ch05-blocking-{int(time.time())}"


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


class FirstAudioProbe:
    """Pass audio through to the speaker and note when the first chunk went."""

    def __init__(self, transport) -> None:
        self._transport = transport
        self.first_audio_at: float | None = None

    async def send_audio(self, chunk: AudioChunk) -> bool:
        accepted = await self._transport.send_audio(chunk)
        normalized = accepted is None or bool(accepted)
        if normalized and self.first_audio_at is None:
            self.first_audio_at = time.monotonic()
        return normalized

    def pending_playout_ms(self) -> float:
        """How much sound the speaker still has to play. ``speak`` asks before each chunk."""
        return self._transport.pending_playout_ms()


def span(journal: InMemoryRingBuffer, name: str, t0: float, **extra) -> None:
    """Record how long one step took, from ``t0`` until now."""
    elapsed_ms = (time.monotonic() - t0) * 1000
    journal.append(
        kind=JournalRecordKind.EVENT,
        name=name,
        session_id=SESSION_ID,
        data={"stage": name.split(".")[1], "elapsed_ms": elapsed_ms, **extra},
    )


async def blocking_agent(client: AsyncOpenAI, user_text: str) -> str:
    """Send the user's words, wait for the whole answer, return it."""
    resp = await client.chat.completions.create(
        model=MODEL,
        reasoning_effort="none",
        messages=[
            {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
            {"role": "user", "content": user_text},
        ],
    )
    return resp.choices[0].message.content or ""


def print_waterfall(steps: list[tuple[str, float]]) -> None:
    """Draw where the silence went: one bar per step, each starting where the last ended."""
    total = sum(ms for _, ms in steps) or 1.0
    elapsed = 0.0
    for name, ms in steps:
        left, right = round(40 * elapsed / total), round(40 * (elapsed + ms) / total)
        print(f"    {name:<25}{' ' * left}{'█' * (right - left):<{40 - left}} {ms:5.0f} ms")
        elapsed += ms


def print_missing_gap(accepted_chunks: int, rejected_chunks: int) -> None:
    """Say why there was no first sound to time, instead of printing a made-up number."""
    if accepted_chunks:
        print("  (turn gap unavailable — accepted TTS audio had no timestamp)")
    elif rejected_chunks:
        print(f"  (turn gap unavailable — transport rejected all {rejected_chunks} TTS chunks)")
    else:
        print("  (turn gap unavailable — TTS produced no audio)")


async def run_turn(
    transport, stt, client, tts, journal, estimated_speech_end_t: float | None = None
) -> None:
    """Collect the transcript, ask the LLM, speak the reply. One step at a time.

    ``estimated_speech_end_t`` is the detector's estimate of the user's last sound.
    """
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

    print(f"  user: {final_text!r}")

    # Step 1: our own code, between the transcript and the LLM call. Next to nothing.
    agent_dispatch = time.monotonic()
    span(
        journal,
        "stage.stt_to_agent",
        stt_final_t,
        at_ms=(agent_dispatch - stt_final_t) * 1000,
    )

    # Step 2: the LLM. We wait for the last token before doing anything with the first.
    agent_start = time.monotonic()
    reply = await blocking_agent(client, final_text)
    agent_end = time.monotonic()
    span(
        journal,
        "stage.agent.execute",
        agent_start,
        prompt=final_text,
        reply=reply,
    )

    # Step 3: TTS. ``speak`` returns once the whole reply has been queued, long after
    # the user starts to hear it, so the probe notes the first chunk on its way past.
    tts_start = time.monotonic()
    print(f"  bot:  {reply!r}")
    audio_probe = FirstAudioProbe(transport)
    accepted_chunks, rejected_chunks = await speak(audio_probe, reply, tts=tts)
    tts_end = time.monotonic()
    first_audio_t = audio_probe.first_audio_at
    tts_first_audio_ms = None if first_audio_t is None else (first_audio_t - tts_start) * 1000
    tts_enqueue_ms = (tts_end - tts_start) * 1000
    span(
        journal,
        "stage.tts.execute",
        tts_start,
        text=reply,
        first_audio_ms=tts_first_audio_ms,
        enqueue_ms=tts_enqueue_ms,
        accepted_chunks=accepted_chunks,
        rejected_chunks=rejected_chunks,
    )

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
            "stt_to_agent_ms": (agent_dispatch - stt_final_t) * 1000,
            "agent_ms": (agent_end - agent_start) * 1000,
            "tts_ms": tts_first_audio_ms,
            "tts_enqueue_ms": tts_enqueue_ms,
            "tts_accepted_chunks": accepted_chunks,
            "tts_rejected_chunks": rejected_chunks,
            "text": reply,
        },
    )
    if total_gap is None:
        print_missing_gap(accepted_chunks, rejected_chunks)
        return
    if rejected_chunks:
        print(f"  (playback queue full: {rejected_chunks} chunks of the reply were dropped)")
    steps = [
        ("LLM, whole answer", (agent_end - agent_dispatch) * 1000),
        ("TTS, first sound", total_gap - (agent_end - stt_final_t) * 1000),
    ]
    if speech_end_to_stt_final is not None:
        steps.insert(0, ("end silence, then STT", speech_end_to_stt_final))
    print_waterfall(steps)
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

            print("Ask something that needs a long answer. Count the silence.\n")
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
