"""Two questions to a real EasyCat Session. The second answer gets interrupted.

You need no API key, microphone, or speaker. The five parts at the edges (phone
line, VAD, STT, agent, TTS) are small fakes defined below. Everything between them
is EasyCat: audio router, TurnManager, pre-roll, STT commits, sentence splitting,
TTS scheduling, outbound queue, cancellation, history repair and journal.

    uv run python docs/teaching/one_turn.py

In the output, ``event`` lines are what an application can subscribe to,
``journal`` lines are extra detail that EasyCat records about itself, and ``world``
lines come from the fake user, speaker and STT. Times are in milliseconds.
"""

import array
import asyncio
import math
import time

from easycat import AudioChunk
from easycat.audio import PCM16_MONO_16K
from easycat.config import EasyConfig, create_session
from easycat.events import (
    AudioIn,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Event,
    STTEvent,
    STTEventType,
    TTSEvent,
    TTSEventType,
    VADStartSpeaking,
    VADStopSpeaking,
)

FRAME_MS = 20  # length of one audio frame
MS_PER_WORD = 80  # fake speaking rate; people take about 350 ms per word
SAMPLES = PCM16_MONO_16K.sample_rate * FRAME_MS // 1000
TONE = array.array("h", (int(8000 * math.sin(i * 0.17)) for i in range(SAMPLES))).tobytes()
SILENCE = bytes(len(TONE))

USER_SAYS = ["What's the weather like?", "Give me the whole week.", "Just tomorrow, please."]
BOT_SAYS = [
    "It is sunny today, with light wind. Take a hat.",
    (
        "Monday will be sunny and warm. Tuesday brings some rain in the morning. "
        "Wednesday turns cold and grey. Thursday clears up again. Friday is lovely. "
        "The weekend looks perfect for a picnic by the lake."
    ),
    "Tomorrow brings rain.",
]

log: list[tuple[float, str, str, str]] = []  # (seconds, source, name, detail)


def world(name: str, detail: str = "") -> None:
    log.append((time.monotonic(), "world", name, detail))


class Line:
    """Transport. The user wears headphones, so the microphone never hears the bot."""

    open = talking = False

    async def connect(self) -> None:
        self.open = True

    async def disconnect(self) -> None:
        self.open = False

    async def receive_audio(self):
        while self.open:  # a microphone never stops: it sends silence between words
            yield AudioChunk(TONE if self.talking else SILENCE, PCM16_MONO_16K)
            await asyncio.sleep(FRAME_MS / 1000)

    async def send_audio(self, chunk: AudioChunk) -> bool:
        # This speaker plays one frame before it accepts the next. Audio that is
        # still waiting stays in EasyCat's outbound queue.
        await asyncio.sleep(chunk.duration_ms / 1000)
        return True  # accepted for delivery (False would mean dropped)

    async def clear_audio(self) -> None:
        world("speaker cleared", "EasyCat called transport.clear_audio()")

    async def say(self, seconds: float, words: str) -> None:
        world("user starts talking", words)
        self.talking = True
        await asyncio.sleep(seconds)
        self.talking = False
        world("user goes quiet")


class LoudnessVAD:
    """VAD. Three loud frames in a row start speech, three quiet frames stop it."""

    speaking, run = False, 0

    async def process(self, chunk: AudioChunk):
        loud = max(array.array("h", chunk.data)) > 1000
        self.run = self.run + 1 if loud != self.speaking else 0
        if self.run == 3:
            self.speaking, self.run = loud, 0
            yield VADStartSpeaking() if loud else VADStopSpeaking()

    def configure(self, **_settings) -> None: ...


class ScriptedSTT:
    """STT. Measures the audio it receives and returns the next scripted sentence."""

    sentences = iter(USER_SAYS)

    async def start_stream(self) -> None:
        self.results: asyncio.Queue[STTEvent | None] = asyncio.Queue()
        self.heard_ms = 0.0
        world("STT stream opened", "the pre-roll is sent first, then live frames")

    async def send_audio(self, chunk: AudioChunk) -> None:
        self.heard_ms += chunk.duration_ms

    async def commit_segment(self) -> bool:  # called as soon as the VAD hears a pause
        world("STT transcribes", f"{self.heard_ms:.0f} ms = pre-roll + speech + pause")
        self.results.put_nowait(STTEvent(STTEventType.FINAL, next(self.sentences)))
        return True

    async def end_stream(self) -> None:
        self.results.put_nowait(None)

    async def events(self):
        while (event := await self.results.get()) is not None:
            yield event


class WeatherAgent:
    """Agent. Streams a scripted reply word by word and keeps its own history."""

    def __init__(self) -> None:
        self.replies = iter(BOT_SAYS)
        self.history: list[list[str]] = []

    async def on_user_turn(self, text: str):
        self.history += [["user", text], ["bot", ""]]
        for word in next(self.replies).split():
            await asyncio.sleep(0.005)  # an LLM writes much faster than anyone speaks
            self.history[-1][1] += word + " "
            yield word + " "

    def apply_interruption(self, delivered_text: str) -> None:
        # EasyCat estimates what the user heard. The agent forgets the rest.
        self.history[-1][1] = delivered_text.strip() + "..."


class FastTTS:
    """TTS. Makes a tone lasting 80 ms per word, ten times as fast as it plays."""

    async def synthesize(self, payload):
        for _ in range(len(payload.text.split()) * MS_PER_WORD // FRAME_MS):
            await asyncio.sleep(FRAME_MS / 1000 / 10)
            yield TTSEvent(TTSEventType.AUDIO, audio=AudioChunk(TONE, PCM16_MONO_16K))

    async def stop(self) -> None: ...

    async def cancel(self) -> None: ...


JOURNAL_DETAIL = {
    "turn_state_changed": lambda d: f"{d['from']} -> {d['to']}  ({d['reason']})",
    "stt_segment_commit_requested": lambda d: "user paused; the turn may still continue",
    "tts_payload_prepared": lambda d: f"next for TTS: {d['prepared_text']!r}",
    "assistant_interruption_notified": lambda d: f"agent told the user heard {d['text_spoken']!r}",
    "turn_total_latency_ms": lambda d: f"{d['value']:.0f} ms, TurnEnded to first TTSAudio",
}


def print_timeline(records) -> None:
    start = log[0][0]
    for r in records:
        if r.name in JOURNAL_DETAIL:
            log.append((r.timing.mono_ns / 1e9, "journal", r.name, JOURNAL_DETAIL[r.name](r.data)))
    streams = {"AgentDelta": 0, "TTSAudio": 0, "AudioOut": 0}
    for when, source, name, detail in sorted(log, key=lambda row: row[0]):
        if name in streams:  # print the first one of each answer, count the rest
            streams[name] += 1
            if streams[name] > 1:
                continue
            detail = f"first of many {detail}"
        elif name in ("BotStoppedSpeaking", "Interruption"):
            detail = f"{streams['TTSAudio']} frames made, {streams['AudioOut']} played"
        elif name == "AgentRequestStarted":
            streams = dict.fromkeys(streams, 0)
        elif name == "user starts talking":
            print()
        print(f"{(when - start) * 1000:6.0f}  {source:<8}{name:<33}{detail}"[:140])


async def main() -> None:
    line, agent = Line(), WeatherAgent()
    session = create_session(
        EasyConfig(
            transport=line, vad=LoudnessVAD(), stt=ScriptedSTT(), agent=agent, tts=FastTTS()
        )
    )

    def on_event(event) -> None:
        if not isinstance(event, AudioIn):  # 50 of these arrive every second
            text = getattr(event, "text", "")
            log.append((event.timestamp, "event", type(event).__name__, text and repr(text)))

    session.on(Event, on_event)  # every event
    bot_started, bot_stopped = asyncio.Event(), asyncio.Event()
    session.on(BotStartedSpeaking, lambda _event: bot_started.set())
    session.on(BotStoppedSpeaking, lambda _event: bot_stopped.set())

    async with session:
        await asyncio.sleep(0.5)
        # Turn 1. Ask, then listen to the whole answer.
        await line.say(0.5, USER_SAYS[0])
        await bot_stopped.wait()  # sent when the last sound has been played
        await asyncio.sleep(0.3)
        # Turn 2. Ask, then talk over the answer. Those words become turn 3.
        bot_started.clear()
        bot_stopped.clear()
        await line.say(0.5, USER_SAYS[1])
        await bot_started.wait()
        await asyncio.sleep(0.8)
        await line.say(0.4, USER_SAYS[2])
        await bot_stopped.wait()  # the interrupted answer never sends it, so this is turn 3's

    records = session.journal.read()  # still readable after the session has stopped
    print_timeline(records)
    print("\nWhat the agent remembers")
    for who, text in agent.history:
        print(f"  {who:<5} {text}")

    # The same story as checks, so that the script fails if EasyCat changes.
    moves = [r.data["reason"] for r in records if r.name == "turn_state_changed"]
    answer = ["vad_silence", "punctuated_silence_timeout", "bot_started"]
    assert moves[:9] == ["vad_speech_start", *answer, "bot_done", "vad_speech_start", *answer]
    assert moves[-5:] == ["barge_in", *answer, "bot_done"]
    names = [name for _, _, name, _ in log]
    assert names.count("speaker cleared") == names.count("Interruption") == 1
    assert names.count("BotStoppedSpeaking") == 2  # none for the interrupted answer
    # Even that answer was synthesized to the end. Only its playback was left to stop.
    words = sum(len(text.split()) for text in BOT_SAYS)
    assert names.count("TTSAudio") == words * MS_PER_WORD // FRAME_MS
    heard = agent.history[3][1]
    assert heard.startswith("Monday will be sunny and warm. Tuesday") and len(heard) < 80
    assert agent.history[5][1].strip() == BOT_SAYS[2]


if __name__ == "__main__":
    asyncio.run(main())
