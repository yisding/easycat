"""Chapter 2 — streaming transcription.

Send microphone audio to a speech-to-text (STT) provider while you talk,
and print partial and final transcripts as they arrive. Then print how
long after your last sound the text was ready. Writes a debug bundle to
``runs/``.

Dependencies:
    uv sync --extra quickstart --group dev
    uv sync --extra quickstart --extra deepgram --group dev  # for --provider deepgram
    export OPENAI_API_KEY=...
    export DEEPGRAM_API_KEY=...  # for --provider deepgram
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.

Run:
    uv run python docs/teaching/02-transcribe/streaming.py
    uv run python docs/teaching/02-transcribe/streaming.py --provider openai
    uv run python docs/teaching/02-transcribe/streaming.py --provider deepgram
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import time
import types
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from easycat import LocalTransportConfig
from easycat.audio_format import PCM16_MONO_24K
from easycat.debug.export import export_debug_bundle
from easycat.events import EventBus, STTEventType
from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
from easycat.runtime.capabilities import close_if_supported
from easycat.stt.factory import STTProviderConfig, create_stt_provider
from easycat.transports.local import LocalTransport

DURATION_S = 5
QUIET_DBFS = -40.0  # anything louder counts as your voice (chapter 0 explains dBFS)
RUNS_DIR = Path(__file__).parent / "runs"
PROVIDERS = ("openai-realtime", "openai", "deepgram")
PROVIDER_ENV_VARS = {
    "openai-realtime": "OPENAI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepgram": "DEEPGRAM_API_KEY",
}
PROVIDER_TIMING = {
    "openai-realtime": "during_audio",
    "openai": "after_stream_end",
    "deepgram": "during_audio",
}


@dataclass
class Clock:
    """The moments that decide how long the user waits, in monotonic seconds."""

    started: float
    last_sound: float | None = None
    mic_closed: float | None = None
    text_ready: float | None = None

    def ms_after_last_sound(self, moment: float | None) -> float | None:
        if moment is None or self.last_sound is None:
            return None
        return (moment - self.last_sound) * 1000


def build_stt_config(provider: str) -> STTProviderConfig:
    """Look up the provider's API key and settings."""
    if provider not in PROVIDER_ENV_VARS:
        choices = ", ".join(PROVIDERS)
        raise ValueError(f"Unknown STT provider {provider!r}; choose one of: {choices}")

    env_var = PROVIDER_ENV_VARS[provider]
    api_key = os.getenv(env_var)
    if not api_key:
        raise SystemExit(f"Set {env_var} in your environment first.")

    params = None
    if provider == "deepgram":
        # Ask Deepgram for the rate the microphone already uses, so nothing
        # has to be resampled on the way.
        params = {
            "sample_rate": PCM16_MONO_24K.sample_rate,
            "event_bus": EventBus(),
        }

    return STTProviderConfig(provider=provider, api_key=api_key, params=params)


def loudness_dbfs(pcm: bytes) -> float:
    """Chapter 0's measurement: 0 is full scale, silence is about -90."""
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    rms = math.sqrt(float(np.mean(samples**2))) if samples.size else 0.0
    return 20 * math.log10(max(rms, 1.0) / 32_768)


async def run_streaming(
    stt,
    transport,
    journal: InMemoryRingBuffer,
    session_id: str,
    *,
    duration_s: float = DURATION_S,
) -> str:
    """Transcribe ``duration_s`` of microphone audio and return the whole text."""
    # Each cleanup is registered the moment there is something to clean up, and
    # runs in reverse order: end the stream, close the provider, close the mic.
    async with AsyncExitStack() as resources:
        resources.push_async_callback(transport.disconnect)
        resources.push_async_callback(close_if_supported, stt)
        await transport.connect()

        await stt.start_stream()
        resources.push_async_callback(stt.end_stream)

        clock = Clock(started=time.monotonic())
        segments: list[str] = []
        print(f"Speak for {duration_s:g} seconds...")

        async def feed_audio() -> None:
            """Send microphone chunks to STT until the time is up."""
            async for chunk in transport.receive_audio():
                await stt.send_audio(chunk)
                now = time.monotonic()
                if loudness_dbfs(chunk.data) > QUIET_DBFS:
                    clock.last_sound = now
                if now - clock.started >= duration_s:
                    break
            clock.mic_closed = time.monotonic()
            # "No more audio is coming." The provider now finishes its last
            # segment. OpenAI's upload API only starts working at this point.
            await stt.end_stream()

        async def consume_events() -> None:
            """Print each partial and final as it arrives, and keep the finals."""
            async for event in stt.events():
                now = time.monotonic()
                offset_ms = (now - clock.started) * 1000
                kind = "FINAL" if event.type == STTEventType.FINAL else "part "
                print(f"  t+{offset_ms:6.0f}ms  [{kind}] {event.text}")
                if event.type == STTEventType.FINAL:
                    # One final is one finished segment. Several can arrive.
                    segments.append(event.text)
                    clock.text_ready = now
                journal.append(
                    kind=JournalRecordKind.EVENT,
                    name=f"stt.{event.type.value}",
                    session_id=session_id,
                    data={
                        "stage": "stt",
                        "event_type": event.type.value,
                        "text": event.text,
                        "offset_ms": offset_ms,  # since the microphone opened
                        "t_ms": now * 1000,  # the clock later chapters use
                    },
                )

        # Both run at once: text comes back while audio is still going out.
        # If one fails, the group stops the other before cleanup begins.
        async with asyncio.TaskGroup() as streams:
            streams.create_task(feed_audio())
            streams.create_task(consume_events())

        text = " ".join(segments)
        report_wait(clock, text, len(segments), journal, session_id)
        return text


def report_wait(
    clock: Clock,
    text: str,
    segment_count: int,
    journal: InMemoryRingBuffer,
    session_id: str,
) -> None:
    """Print and journal how long the text took, counted from the last sound."""
    wait_ms = clock.ms_after_last_sound(clock.text_ready)
    open_ms = clock.ms_after_last_sound(clock.mic_closed)
    plural = "" if segment_count == 1 else "s"
    print(f"\n{segment_count} segment{plural}: {text or '<nothing recognized>'}")
    if wait_ms is None or open_ms is None:
        print(f"No text, or no sound above {QUIET_DBFS:g} dBFS. Is the right microphone selected?")
    elif wait_ms < 0:
        print("The text was ready before the last loud sound. Something was still making noise.")
    else:
        print(f"Text ready {wait_ms:.0f} ms after you stopped speaking.")
        if wait_ms > open_ms:
            print(f"  {open_ms:.0f} ms of that passed before the script closed the microphone.")
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="stt.text_ready",
        session_id=session_id,
        data={
            "stage": "stt",
            "text": text,
            "segments": segment_count,
            "last_sound_to_text_ms": wait_ms,
            "last_sound_to_mic_closed_ms": open_ms,
        },
    )


def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
    """Save the journal. Called from ``finally``: a failed run is the one to read."""
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{session_id}.bundle"
    export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
    print(f"\nWrote bundle → {path}")


async def main(provider: str = PROVIDERS[0]) -> None:
    config = build_stt_config(provider)
    session_id = f"ch02-streaming-{provider}-{int(time.time())}"

    journal = InMemoryRingBuffer(capacity=10_000)
    # Only the config differs between providers. The code that sends audio and
    # reads events is the same for all of them.
    stt = create_stt_provider(config)
    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

    journal.append(
        kind=JournalRecordKind.EVENT,
        name="stt.provider.selected",
        session_id=session_id,
        data={
            "provider": provider,
            "credential_env": PROVIDER_ENV_VARS[provider],
            "event_timing": PROVIDER_TIMING[provider],
        },
    )

    try:
        await run_streaming(stt, transport, journal, session_id)
    finally:
        write_bundle(journal, session_id)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=PROVIDERS,
        default=PROVIDERS[0],
        help="openai-realtime and deepgram answer while you speak; openai answers afterwards.",
    )
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args().provider))
