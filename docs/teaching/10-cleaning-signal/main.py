"""Chapter 10: take the bot's own voice out of the microphone.

    uv run python docs/teaching/10-cleaning-signal/main.py             # echo cancellation on
    uv run python docs/teaching/10-cleaning-signal/main.py --aec off   # hear the problem
    uv run python docs/teaching/10-cleaning-signal/main.py --nr on     # noise reduction too

Chapter 9's bot stops when it hears speech. On a loudspeaker the first speech it
hears is its own. Here every microphone chunk first goes through an echo canceller
(AEC), which is told what the speaker has just played and subtracts it, and then,
if you ask for it, through a noise reducer (NR). Only then does the VAD listen.

Dependencies:
    uv sync --extra quickstart --extra deepgram --extra rnnoise --group dev
    # quickstart brings the echo canceller, rnnoise the noise reducer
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
from dataclasses import dataclass, field
from pathlib import Path

from openai import AsyncOpenAI

from easycat import CancelToken, LocalTransportConfig
from easycat.audio_format import PCM16_MONO_24K, AudioChunk
from easycat.debug.export import export_debug_bundle
from easycat.echo_cancellation import EchoCancellationConfig, create_echo_canceller
from easycat.events import (
    EventBus,
    STTEventType,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.noise_reduction import NoiseReducerConfig, create_noise_reducer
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
SESSION_ID = f"ch10-clean-{int(time.time())}"

MAX_QUEUED_MS = 2_000  # stop sending while this much audio is waiting to play
PLAYOUT_POLL_S = 0.02
PLAYOUT_MARGIN_S = 0.5

BYTES_PER_SECOND = 24_000 * 2  # PCM16 mono at 24 kHz
CHARS_PER_SECOND = 15  # a guess, used only while a sentence is still being synthesized


# ── What did the user hear? ───────────────────────────────────────


def cut_at_word(text: str, share: float) -> str:
    """The first ``share`` of a sentence, without half a word at the end."""
    cut = int(len(text) * share)
    if text[cut : cut + 1].strip():  # mid-word: go back to the last space
        cut = text.rfind(" ", 0, cut) + 1
    return text[:cut].strip()


@dataclass
class SpokenSentence:
    text: str
    audio_bytes: int = 0  # audio the transport has taken so far
    finished: bool = False  # True once TTS has made all of it

    def full_size(self) -> int:
        """Bytes the whole sentence takes. Exact when finished, else a guess."""
        if self.finished:
            return self.audio_bytes
        guess = len(self.text) * BYTES_PER_SECOND // CHARS_PER_SECOND
        return max(self.audio_bytes, guess)


@dataclass
class TurnLedger:
    """What one reply sent to the speaker, sentence by sentence."""

    sentences: list[SpokenSentence] = field(default_factory=list)

    def start_sentence(self, text: str) -> SpokenSentence:
        self.sentences.append(SpokenSentence(text))
        return self.sentences[-1]

    @property
    def bytes_accepted(self) -> int:
        return sum(sentence.audio_bytes for sentence in self.sentences)

    def heard_text(self, unplayed_bytes: int = 0) -> str:
        """The words that had left the speaker, given the audio still queued."""
        played = self.bytes_accepted - unplayed_bytes
        heard: list[str] = []
        for sentence in self.sentences:
            if played <= 0:
                break
            if not sentence.audio_bytes:
                continue
            share = min(1.0, played / sentence.full_size())
            heard.append(cut_at_word(sentence.text, share))
            played -= sentence.full_size()
        return " ".join(part for part in heard if part)


# ── Cleaning ──────────────────────────────────────────────────────


class Off:
    """Stands in for a stage that is switched off."""

    async def process(self, chunk):
        return chunk

    def feed_reference(self, chunk) -> None:
        pass

    def version_info(self) -> dict[str, str]:
        return {"provider": "off"}


async def clean_audio_pipeline(transport, aec, nr):
    """Microphone, then AEC, then NR. The detector gets what comes out."""
    async for chunk in transport.receive_audio():
        # First tell the canceller what the speaker has just played, so that
        # it knows the sound before its echo turns up in the microphone.
        for played in transport.drain_aec_reference_frames():
            aec.feed_reference(played)
        chunk = await aec.process(chunk)
        chunk = await nr.process(chunk)
        yield chunk


# ── Listening ─────────────────────────────────────────────────────


class MiniTurnDetector:
    """Chapter 4's detector. It also writes the VAD's decisions to the journal."""

    def __init__(
        self,
        vad,
        journal,
        preroll_frames: int = PREROLL_FRAMES,
        silence_wait_ms: int = END_SILENCE_MS,
    ) -> None:
        self._vad = vad
        self._journal = journal
        self._preroll: collections.deque[AudioChunk] = collections.deque(maxlen=preroll_frames)
        self._silence_wait_ms = silence_wait_ms
        self._speaking = False

    def _record(self, name: str) -> None:
        self._journal.append(
            kind=JournalRecordKind.EVENT,
            name=name,
            session_id=SESSION_ID,
            data={"stage": "vad", "t_ms": time.monotonic() * 1000},
        )

    async def frames(self, audio_iter):
        async for chunk in audio_iter:
            vad_events = [ev async for ev in self._vad.process(chunk)]
            for ev in vad_events:
                if isinstance(ev, VADStartSpeaking):
                    self._speaking = True
                    self._record("vad.start")
                    yield "speech_started", None
                    while self._preroll:
                        yield "frame", self._preroll.popleft()
                elif isinstance(ev, VADStopSpeaking):
                    self._speaking = False
                    self._record("vad.stop")
                    # VAD speaks up only after the wait, so the user's last
                    # sound was that long ago.
                    yield "speech_ended", time.monotonic() - self._silence_wait_ms / 1000
            if self._speaking:
                yield "frame", chunk
            else:
                self._preroll.append(chunk)


async def mic_producer(detector, cleaned_audio, queue: asyncio.Queue) -> None:
    """Listen for the whole call, also while the bot is talking."""
    async for tag, chunk in detector.frames(cleaned_audio):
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


async def run_agent(client, messages, sentence_queue, cancel: CancelToken) -> None:
    """Stream the reply and pass it on one sentence at a time."""
    stream = await client.chat.completions.create(
        model=MODEL,
        reasoning_effort="none",
        messages=messages,
        stream=True,
    )
    buffer = ""
    async for chunk in stream:
        if cancel.is_cancelled:
            break
        delta = chunk.choices[0].delta.content or ""
        if not delta:
            continue
        buffer += delta
        ready, buffer = split_at_sentence_boundaries(buffer)
        if ready.strip():
            spoken = strip_markdown(ready).strip()
            if spoken:
                await sentence_queue.put(spoken)
    if buffer.strip() and not cancel.is_cancelled:
        spoken = strip_markdown(buffer).strip()
        if spoken:
            await sentence_queue.put(spoken)
    await sentence_queue.put(None)


async def wait_for_room(transport, cancel: CancelToken) -> None:
    """Hold the next piece back while plenty of audio is still waiting to play.

    TTS makes speech several times faster than it plays. LocalTransport keeps ten
    seconds and drops the rest, so a long reply sent at full speed loses its end.
    """
    queued_ms = transport.pending_playout_ms()
    while queued_ms > MAX_QUEUED_MS and not cancel.is_cancelled:
        await asyncio.sleep(PLAYOUT_POLL_S)
        queued_ms = transport.pending_playout_ms()


async def drain_to_speaker(tts, transport, sentence_queue, cancel, ledger, journal) -> None:
    """Synthesise sentence by sentence and note how much audio each one got."""
    while True:
        text = await sentence_queue.get()
        if text is None or cancel.is_cancelled:
            break
        sentence = ledger.start_sentence(text)
        async for event in tts.synthesize(TTSInput(text=text)):
            if cancel.is_cancelled:
                await tts.cancel()
                break
            if event.type == TTSEventType.AUDIO and event.audio is not None:
                await wait_for_room(transport, cancel)
                if not cancel.is_cancelled and await transport.send_audio(event.audio):
                    sentence.audio_bytes += len(event.audio.data)
        sentence.finished = not cancel.is_cancelled
        journal.append(
            kind=JournalRecordKind.EVENT,
            name="stage.tts.execute",
            session_id=SESSION_ID,
            data={
                "stage": "tts",
                "text": text,
                "bytes_accepted_so_far": ledger.bytes_accepted,
                "cancelled": cancel.is_cancelled,
            },
        )


async def wait_for_playout(transport, cancel: CancelToken) -> None:
    """Return when the speaker has played what we queued, or on a barge-in.

    Until then the reply is not over: there is still sound to stop. The deadline
    is for a scrap of audio too short to start playback; it is thrown away so it
    cannot turn up at the start of the next reply.
    """
    deadline = time.monotonic() + transport.pending_playout_ms() / 1000 + PLAYOUT_MARGIN_S
    while transport.pending_playout_ms() > 0 and not cancel.is_cancelled:
        if time.monotonic() > deadline:
            await transport.clear_audio()
            return
        await asyncio.sleep(PLAYOUT_POLL_S)


@dataclass
class Reply:
    """A reply that is running in the background."""

    task: asyncio.Task
    token: CancelToken
    ledger: TurnLedger


def start_reply(client, tts, transport, journal, history) -> Reply:
    """Start answering without waiting for it, so the coordinator keeps listening."""
    cancel = CancelToken()
    ledger = TurnLedger()

    async def speak() -> None:
        sentences: asyncio.Queue = asyncio.Queue()
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(run_agent(client, list(history), sentences, cancel))
            tasks.create_task(drain_to_speaker(tts, transport, sentences, cancel, ledger, journal))
        await wait_for_playout(transport, cancel)
        if not cancel.is_cancelled:
            said = ledger.heard_text()  # nothing left in the queue: all of it
            history.append({"role": "assistant", "content": said})
            print(f"  history, bot: {said!r}")

    return Reply(asyncio.create_task(speak()), cancel, ledger)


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


# ── Interrupting ──────────────────────────────────────────────────


async def route_barge_in(tag, reply: Reply | None, transport, journal, history):
    """Stop a running reply when the user speaks. Returns ``(reply, consumed)``."""
    if reply is None:
        return None, False
    if reply.task.done():
        await observe_bot_task(reply.task, journal)
        return None, False
    if tag != "speech_started":
        return reply, True

    started_at = time.monotonic()
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="interruption.start",
        session_id=SESSION_ID,
        data={"stage": "vad", "t_ms": started_at * 1000},
    )
    reply.token.cancel()
    # Read the queue before emptying it: this is the part nobody will hear.
    unplayed_bytes = int(transport.pending_playout_ms() * BYTES_PER_SECOND / 1000)
    heard = reply.ledger.heard_text(unplayed_bytes)
    await transport.clear_audio()
    clear_returned_at = time.monotonic()

    # The speaker is quiet. Now there is time to tidy up.
    await observe_bot_task(reply.task, journal)
    bot_returned_at = time.monotonic()
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="interruption.cancel_complete",
        session_id=SESSION_ID,
        data={
            "stage": "interruption",
            "cancel_to_clear_audio_return_ms": (clear_returned_at - started_at) * 1000,
            "cancel_to_bot_task_return_ms": (bot_returned_at - started_at) * 1000,
            "t_ms": bot_returned_at * 1000,
        },
    )
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="interruption.estimate",
        session_id=SESSION_ID,
        data={
            "stage": "interruption",
            "full_text": " ".join(sentence.text for sentence in reply.ledger.sentences),
            "heard_text": heard,
            "bytes_accepted": reply.ledger.bytes_accepted,
            "bytes_unplayed": unplayed_bytes,
        },
    )
    if heard:
        history.append({"role": "assistant", "content": f"{heard}..."})
    print(f"  history, bot (interrupted): {heard!r}")
    # Not consumed: this speech_started also opens the user's next turn.
    return None, False


async def shutdown_coordinator(stt, reply: Reply | None, journal) -> None:
    """Close whatever is still open when the program ends."""
    try:
        if stt is not None:
            try:
                await stt.end_stream()
            finally:
                await close_if_supported(stt)
    finally:
        if reply is not None:
            reply.token.cancel()
            reply.task.cancel()
            await observe_bot_task(reply.task, journal)


async def coordinator(mic_queue, stt_factory, client, tts, transport, journal) -> None:
    """Turn microphone events into turns, replies and interruptions."""
    history: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    stt = None
    reply: Reply | None = None

    try:
        while True:
            tag, chunk = await mic_queue.get()

            reply, consumed = await route_barge_in(tag, reply, transport, journal, history)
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


def create_cleaners(aec_flag: str, nr_flag: str):
    """Build both stages. ``fallback_policy="error"``: no silent stand-ins here."""
    aec, nr = Off(), Off()
    if aec_flag == "on":
        aec = create_echo_canceller(EchoCancellationConfig(enabled=True, fallback_policy="error"))
    if nr_flag == "on":
        nr = create_noise_reducer(NoiseReducerConfig(fallback_policy="error"))
    return aec, nr


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="A bot you can interrupt without headphones.")
    parser.add_argument("--aec", choices=("on", "off"), default="on", help="echo cancellation")
    parser.add_argument("--nr", choices=("on", "off"), default="off", help="noise reduction")
    return parser.parse_args()


async def main(aec_flag: str, nr_flag: str, transport_type=LocalTransport) -> None:
    """``transport_type`` is there for wrong_order.py, which swaps in a faulty one."""
    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
        raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")

    journal = InMemoryRingBuffer(capacity=10_000)
    transport = transport_type(LocalTransportConfig(audio_format=PCM16_MONO_24K))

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

            aec, nr = create_cleaners(aec_flag, nr_flag)
            resources.push_async_callback(close_if_supported, nr)
            resources.push_async_callback(close_if_supported, aec)
            backends = {
                "aec": aec.version_info()["provider"],
                "nr": nr.version_info()["provider"],
            }
            print(f"Echo cancellation: {backends['aec']}   Noise reduction: {backends['nr']}")
            journal.append(
                kind=JournalRecordKind.EVENT,
                name="audio.config",
                session_id=SESSION_ID,
                data={"stage": "audio", **backends, "transport": transport_type.__name__},
            )

            vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
            resources.push_async_callback(close_if_supported, vad)
            detector = MiniTurnDetector(vad, journal)

            client = AsyncOpenAI()
            resources.push_async_callback(close_if_supported, client)
            tts = create_tts_provider(
                TTSProviderConfig(provider="openai", api_key=os.environ["OPENAI_API_KEY"])
            )
            resources.push_async_callback(close_if_supported, tts)

            print("Loudspeaker, no headphones. Start at low volume. Ctrl-C to stop.\n")

            cleaned = clean_audio_pipeline(transport, aec, nr)
            mic_queue: asyncio.Queue = asyncio.Queue()
            try:
                await asyncio.gather(
                    mic_producer(detector, cleaned, mic_queue),
                    coordinator(mic_queue, stt_factory, client, tts, transport, journal),
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
    finally:
        write_bundle(journal, f"{SESSION_ID}-aec{aec_flag}-nr{nr_flag}")


if __name__ == "__main__":
    args = parse_args()
    try:
        asyncio.run(main(args.aec, args.nr))
    except KeyboardInterrupt:
        pass
