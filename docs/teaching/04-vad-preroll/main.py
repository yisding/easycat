"""Chapter 4 — VAD + pre-roll.

The same parrot as chapter 3, but it listens to the microphone instead of
watching for text. A voice activity detector (VAD) says when speech starts
and stops, and a small buffer keeps the sound from just before it noticed.

    uv run python docs/teaching/04-vad-preroll/main.py
    uv run python docs/teaching/04-vad-preroll/main.py --no-preroll
    uv run python docs/teaching/04-vad-preroll/main.py --end-silence-ms 200

``vad_trace.py`` shows the same ideas without a microphone or any key.

Dependencies:
    uv sync --extra quickstart --extra deepgram --group dev
    export OPENAI_API_KEY=...      # OpenAI TTS
    export DEEPGRAM_API_KEY=...    # Streaming STT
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

from easycat import LocalTransportConfig
from easycat.audio_format import PCM16_MONO_24K, AudioChunk
from easycat.debug.export import export_debug_bundle
from easycat.events import EventBus, STTEventType, VADStartSpeaking, VADStopSpeaking
from easycat.recipes import speak
from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
from easycat.runtime.capabilities import close_if_supported
from easycat.stt.factory import STTProviderConfig, create_stt_provider
from easycat.transports.local import LocalTransport
from easycat.vad import VADConfig
from easycat.vad.factory import create_vad

END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
RUNS_DIR = Path(__file__).parent / "runs"


class MiniTurnDetector:
    """Turn a stream of microphone chunks into turns.

    Yields one tagged event at a time:

        ("speech_started", None)   once per turn, when the VAD is sure
        ("frame",          chunk)  the pre-roll first, then live audio
        ("speech_ended",   time)   once per turn; ``time`` is our estimate of
                                   when the user's last sound happened
    """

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


def record_delivery(
    journal: InMemoryRingBuffer,
    *,
    session_id: str,
    text: str,
    accepted_chunks: int,
    rejected_chunks: int,
) -> None:
    """Record how much of the reply the transport took. Chapter 9 uses this."""
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="parrot.delivery",
        session_id=session_id,
        data={
            "stage": "parrot",
            "committed_text": text,
            "accepted_chunks": accepted_chunks,
            "rejected_chunks": rejected_chunks,
            "t_ms": time.monotonic() * 1000,
        },
    )
    if rejected_chunks:
        print(
            "  transport rejected "
            f"{rejected_chunks}/{accepted_chunks + rejected_chunks} audio chunks"
        )


async def parrot(
    transport,
    stt_factory,
    detector: MiniTurnDetector,
    journal: InMemoryRingBuffer,
    session_id: str,
) -> None:
    """For each turn: stream its audio to STT, join the finals, say them back."""
    stt = None
    collected_final = ""

    try:
        async for tag, chunk in detector.frames(transport.receive_audio()):
            if tag == "speech_started":
                if stt is None:
                    stt = stt_factory()
                    await stt.start_stream()
                    collected_final = ""
                    journal.append(
                        kind=JournalRecordKind.EVENT,
                        name="turn.started",
                        session_id=session_id,
                        data={"stage": "turn", "t_ms": time.monotonic() * 1000},
                    )

            elif tag == "frame" and stt is not None:
                await stt.send_audio(chunk)

            elif tag == "speech_ended" and stt is not None:
                # Ending the stream makes STT send whatever it still owes us.
                # One turn can yield several FINAL segments, each with only its
                # own words, so join them. If the VAD was fooled by a noise, no
                # FINAL arrives and the parrot stays quiet.
                active_stt = stt
                finals: list[str] = []
                try:
                    await active_stt.end_stream()
                    async for event in active_stt.events():
                        if event.type == STTEventType.FINAL and event.text.strip():
                            finals.append(" ".join(event.text.split()))
                    collected_final = " ".join(finals)
                finally:
                    stt = None
                    await close_if_supported(active_stt)

                journal.append(
                    kind=JournalRecordKind.EVENT,
                    name="turn.ended",
                    session_id=session_id,
                    data={
                        "stage": "turn",
                        "t_ms": time.monotonic() * 1000,
                        "text": collected_final,
                    },
                )

                if collected_final.strip():
                    print(f"  → parrot: {collected_final!r}")
                    accepted_chunks, rejected_chunks = await speak(transport, collected_final)
                    record_delivery(
                        journal,
                        session_id=session_id,
                        text=collected_final,
                        accepted_chunks=accepted_chunks,
                        rejected_chunks=rejected_chunks,
                    )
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
    parser = argparse.ArgumentParser(description="A parrot that waits for you to stop talking.")
    parser.add_argument(
        "--no-preroll",
        action="store_true",
        help="Throw away the sound from before the VAD noticed you.",
    )
    parser.add_argument(
        "--end-silence-ms",
        type=int,
        default=END_SILENCE_MS,
        help="Quiet needed before a turn is over (default: %(default)s).",
    )
    args = parser.parse_args()

    oai_key = os.getenv("OPENAI_API_KEY")
    dg_key = os.getenv("DEEPGRAM_API_KEY")
    if not oai_key or not dg_key:
        raise SystemExit("Set OPENAI_API_KEY (TTS) and DEEPGRAM_API_KEY (STT).")

    preroll = 0 if args.no_preroll else PREROLL_FRAMES
    session_id = f"ch04-vad-{'nopreroll' if args.no_preroll else 'preroll'}-{int(time.time())}"
    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
    print(f"Pre-roll: {preroll * 20} ms. End silence: {args.end_silence_ms} ms.")

    journal = InMemoryRingBuffer(capacity=10_000)
    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

    def stt_factory():
        return create_stt_provider(
            STTProviderConfig(
                provider="deepgram",
                api_key=dg_key,
                params={"sample_rate": 24000, "event_bus": EventBus()},
            )
        )

    try:
        async with AsyncExitStack() as resources:
            resources.push_async_callback(transport.disconnect)
            await transport.connect()

            vad = create_vad(VADConfig(min_silence_duration_ms=args.end_silence_ms))
            resources.push_async_callback(close_if_supported, vad)
            detector = MiniTurnDetector(
                vad, preroll_frames=preroll, silence_wait_ms=args.end_silence_ms
            )

            print("Speak. The parrot answers when you stop. Ctrl-C to quit.")
            try:
                await parrot(transport, stt_factory, detector, journal, session_id)
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
    finally:
        write_bundle(journal, session_id)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
