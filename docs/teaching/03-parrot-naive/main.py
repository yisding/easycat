"""Chapter 3 — Parrot, the naive way.

A bot that says back whatever it thinks you just said. It decides that you have
finished when no new text has arrived from STT for half a second. That rule is
broken on purpose, in more ways than it looks.

Run it, wear headphones, and say "The capital of France is... uh... Paris":

    uv run python docs/teaching/03-parrot-naive/main.py

Dependencies:
    uv sync --extra quickstart --extra deepgram --group dev
    export OPENAI_API_KEY=...      # OpenAI TTS
    export DEEPGRAM_API_KEY=...    # mid-speech STT partials
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import asyncio
import os
import time
import types
from contextlib import AsyncExitStack
from pathlib import Path

from easycat import LocalTransportConfig
from easycat.audio_format import PCM16_MONO_24K
from easycat.debug.export import export_debug_bundle
from easycat.events import Error, EventBus, STTEvent, STTEventType
from easycat.recipes import speak
from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
from easycat.runtime.capabilities import close_if_supported
from easycat.stt.factory import STTProviderConfig, create_stt_provider
from easycat.transports.local import LocalTransport

SILENCE_TIMEOUT_S = 0.5  # no new text for this long means "you have finished"
RUNS_DIR = Path(__file__).parent / "runs"
SESSION_ID = f"ch03-parrot-{int(time.time())}"
STTQueueItem = tuple[int, STTEvent, float] | None


# ── The parrot. This is the chapter. ──────────────────────────────


async def parrot_events(
    transport,
    ev_queue: asyncio.Queue[STTQueueItem],
    journal: InMemoryRingBuffer,
    start: float,
) -> None:
    """Say the latest text back whenever STT has been silent for the timeout."""
    last_text = ""
    while True:
        try:
            item = await asyncio.wait_for(ev_queue.get(), timeout=SILENCE_TIMEOUT_S)
        except TimeoutError:
            if last_text:
                record_fire(journal, text=last_text, offset_ms=(time.monotonic() - start) * 1000)
                await speak_and_record(transport, journal, last_text, start)
                last_text = ""
            continue
        if item is None:  # the STT stream has ended
            break
        event_id, event, received_offset_ms = item
        # Acting on a partial breaks chapter 2's rule. Keeping only the newest
        # text breaks another one. Both are on purpose.
        last_text = event.text
        offset_ms = (time.monotonic() - start) * 1000
        kind = "FINAL" if event.type == STTEventType.FINAL else "part "
        print(f"  t+{offset_ms:6.0f}ms  [{kind}] {event.text}")
        record_stt_consumed(
            journal,
            event_id=event_id,
            event=event,
            received_offset_ms=received_offset_ms,
            consumed_offset_ms=offset_ms,
            queue_depth=ev_queue.qsize(),
        )


async def speak_and_record(
    transport, journal: InMemoryRingBuffer, text: str, start: float
) -> None:
    """Turn text into sound, queue it for the speaker, and note what was queued."""
    accepted_chunks, rejected_chunks = await speak(transport, text)
    record_delivery(
        journal,
        text=text,
        accepted_chunks=accepted_chunks,
        rejected_chunks=rejected_chunks,
        offset_ms=(time.monotonic() - start) * 1000,
    )


async def feed_audio(stt, transport) -> None:
    """Microphone to STT, all the time, even while the parrot is talking."""
    async for chunk in transport.receive_audio():
        await stt.send_audio(chunk)


async def listen_stt(
    stt,
    ev_queue: asyncio.Queue[STTQueueItem],
    journal: InMemoryRingBuffer,
    start: float,
    provider_errors: list[BaseException] | None = None,
) -> None:
    """Move STT events to the parrot's queue, noting when each one arrived."""
    event_id = 0
    async for event in stt.events():
        event_id += 1
        received_offset_ms = (time.monotonic() - start) * 1000
        record_stt_received(
            journal,
            event_id=event_id,
            event=event,
            offset_ms=received_offset_ms,
            queue_depth=ev_queue.qsize(),
        )
        await ev_queue.put((event_id, event, received_offset_ms))
    # A lost connection also ends this stream, and its Error event is delivered by
    # a task that has not run yet. Let it run, so a failure is not mistaken for a
    # normal end.
    await asyncio.sleep(0)
    if provider_errors:
        raise provider_errors[-1]
    await ev_queue.put(None)


# ── Journal records, read back by inspect_timeout.py ──────────────


def record_stt_received(
    journal: InMemoryRingBuffer,
    *,
    event_id: int,
    event: STTEvent,
    offset_ms: float,
    queue_depth: int,
) -> None:
    """Record when an STT event reached this process."""
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="stt.received",
        session_id=SESSION_ID,
        data={
            "stage": "stt",
            "event_id": event_id,
            "event_type": event.type.value,
            "text": event.text,
            "offset_ms": offset_ms,
            "queue_depth_before_put": queue_depth,
        },
    )


def record_stt_consumed(
    journal: InMemoryRingBuffer,
    *,
    event_id: int,
    event: STTEvent,
    received_offset_ms: float,
    consumed_offset_ms: float,
    queue_depth: int,
) -> None:
    """Record when the parrot got round to reading it (late, if it was speaking)."""
    journal.append(
        kind=JournalRecordKind.EVENT,
        name=f"stt.{event.type.value}",
        session_id=SESSION_ID,
        data={
            "stage": "stt",
            "event_id": event_id,
            "event_type": event.type.value,
            "text": event.text,
            "offset_ms": consumed_offset_ms,
            "received_offset_ms": received_offset_ms,
            "consumer_lag_ms": consumed_offset_ms - received_offset_ms,
            "queue_depth_after_get": queue_depth,
        },
    )


def record_fire(journal: InMemoryRingBuffer, *, text: str, offset_ms: float) -> None:
    """Record the moment the parrot decided that you had finished."""
    print(f"  t+{offset_ms:6.0f}ms  PARROT → {text!r}")
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="parrot.fire",
        session_id=SESSION_ID,
        data={
            "stage": "parrot",
            "committed_text": text,
            "silence_timeout_s": SILENCE_TIMEOUT_S,
            "offset_ms": offset_ms,
        },
    )


def record_delivery(
    journal: InMemoryRingBuffer,
    *,
    text: str,
    accepted_chunks: int,
    rejected_chunks: int,
    offset_ms: float,
) -> None:
    """Record how much of the reply the transport took. Chapter 9 uses this."""
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="parrot.delivery",
        session_id=SESSION_ID,
        data={
            "stage": "parrot",
            "committed_text": text,
            "accepted_chunks": accepted_chunks,
            "rejected_chunks": rejected_chunks,
            "offset_ms": offset_ms,
        },
    )
    if rejected_chunks:
        print(
            "  transport rejected "
            f"{rejected_chunks}/{accepted_chunks + rejected_chunks} audio chunks"
        )


# ── Starting and stopping cleanly. Skip this on a first read. ─────


class ParrotEventStreamEndedError(RuntimeError):
    """Tells the TaskGroup that the STT stream ended, so the microphone task can stop."""


async def stop_when_parrot_ends(
    transport,
    ev_queue: asyncio.Queue[STTQueueItem],
    journal: InMemoryRingBuffer,
    start: float,
) -> None:
    """When the STT stream ends, stop the microphone task too."""
    await parrot_events(transport, ev_queue, journal, start)
    raise ParrotEventStreamEndedError


async def run_parrot(
    stt,
    transport,
    journal: InMemoryRingBuffer,
    provider_errors: list[BaseException] | None = None,
) -> None:
    """Connect, run the three tasks until one stops, then release everything."""
    async with AsyncExitStack() as resources:
        # Registered before connect(), so a failed start still releases both.
        resources.push_async_callback(transport.disconnect)
        resources.push_async_callback(close_if_supported, stt)
        await transport.connect()

        await stt.start_stream()
        resources.push_async_callback(stt.end_stream)

        start = time.monotonic()
        print("Naive parrot. Talk to it. Ctrl-C when you're sick of it.")
        ev_queue: asyncio.Queue[STTQueueItem] = asyncio.Queue()
        observed_provider_errors = provider_errors if provider_errors is not None else []

        try:
            async with asyncio.TaskGroup() as streams:
                streams.create_task(feed_audio(stt, transport))
                streams.create_task(
                    listen_stt(stt, ev_queue, journal, start, observed_provider_errors)
                )
                streams.create_task(stop_when_parrot_ends(transport, ev_queue, journal, start))
        except* ParrotEventStreamEndedError:
            pass  # a normal end; the TaskGroup has already stopped the microphone task


def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
    """Save the journal. Called from ``finally``: a failed run is the one to read."""
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{session_id}.bundle"
    export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
    print(f"\nWrote bundle → {path}")


async def main() -> None:
    oai_key = os.getenv("OPENAI_API_KEY")
    dg_key = os.getenv("DEEPGRAM_API_KEY")
    if not oai_key or not dg_key:
        raise SystemExit("Set OPENAI_API_KEY (for TTS) and DEEPGRAM_API_KEY (for STT).")

    journal = InMemoryRingBuffer(capacity=10_000)
    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

    # Deepgram sends partials while you are still talking, which the timer needs.
    # ``sample_rate=24000`` matches the microphone format above. A provider that
    # loses its connection for good reports it on the event bus.
    provider_errors: list[BaseException] = []
    event_bus = EventBus()
    event_bus.subscribe(Error, lambda event: provider_errors.append(event.exception))
    stt = create_stt_provider(
        STTProviderConfig(
            provider="deepgram",
            api_key=dg_key,
            params={"sample_rate": 24000, "event_bus": event_bus},
        )
    )

    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
    try:
        await run_parrot(stt, transport, journal, provider_errors)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        write_bundle(journal, SESSION_ID)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
