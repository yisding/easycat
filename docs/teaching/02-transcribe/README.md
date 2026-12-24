# Chapter 2 — Transcribe

<!-- BEGIN auto:navigation -->
**Progress: 3 of 16** · [← Chapter 1 — Echo](../01-echo/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 3 — Parrot, the Naive Way →](../03-parrot-naive/)
<!-- END auto:navigation -->

> Turn speech into text while someone is still speaking, and measure how long after their last
> sound the text is ready. By the end you can explain why a transcript changes its mind and when
> you can trust it.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 0 — Hello, Audio (optional, one minute)</summary>

Answer from memory, then run the check:

You halve the rate of a 6,000 Hz tone, from 16,000 to 8,000 samples a second, by throwing away
every second sample. What do you hear? And how long does one second of 24,000 Hz audio last if
you play it as 16,000 Hz?

```bash
uv run python docs/teaching/00-hello-audio/pcm_lab.py
```

</details>
<!-- END auto:spaced-retrieval -->

## A transcript that changes its mind

Turn on live captions in a video call and watch one line closely. "Book a table for" becomes "book
a table for two", then "for twelve". A second later it settles, gains a capital letter and a full
stop, and stops moving.

That flicker looks like a flaw. It comes from the only way to be quick: the recognizer shows you
its best guess now, and corrects it when more sound arrives. To write software on top of it, you
need to know where the guesses come from and when they stop changing.

## How sound becomes words

**Speech to text** (STT, also called speech recognition) happens in three steps.

**First, the samples become a picture.** A single sample says almost nothing. What separates "s"
from "ah" is how the energy is spread between low and high pitches, and how that changes. So the
recognizer takes the
[last 25 ms of sound, every 10 ms](https://web.stanford.edu/~jurafsky/slp3/15.pdf), and measures
how much energy lies in each band of pitches. The result is a **spectrogram**. This script draws
one with text characters, for an artificial "s", "ah", a pause, and another "s":

```bash
uv run python docs/teaching/02-transcribe/sound_picture.py
```

```text
 5600-8000 Hz |++++++++++++++=                        .         ++++++++++++++|
 4300-5600 Hz |++++++++++++=+=                        .         =++++++++++++=|
 3300-4300 Hz |             .-........................:                       |
 2500-3300 Hz |             .-.......................:-                       |
 1900-2500 Hz |             :=.......................:=                       |
 1400-1900 Hz |             =**************************                       |
 1100-1400 Hz |             *@@@@@@@@@@@@@@@@@@@@@@@@@%                       |
  800-1100 Hz |             +%@@@@@@@@@@@@@@@@@@@@@@@@#                       |
  600-800  Hz |             *@@@@@@@@@@@@@@@@@@@@@@@@@%                       |
  400-600  Hz |             *@%%%%%%%%%%%%%%%%%%%%%%%%%                       |
  250-400  Hz |             +#=======================*#                       |
  100-250  Hz |             +#.......................+#                       |
              |      s                   ah             pause         s       |
```

Time runs to the right, one column per 10 ms. The hiss sits at the top and the vowel in the middle,
and you could tell them apart from across the room. With a phone line's 8,000 samples a second, the
top two rows would be empty.

**Second, a neural network reads the picture.** It has seen a great many hours of recorded speech
together with the matching text. For each stretch of the picture it gives a score to every possible
piece of a word.

**Third, the words have to make sense together.** Sound alone is often not enough. "Fifteen" and
"fifty" differ by a quiet "n" and the length of a vowel, and "two", "too" and "to" do not differ at
all. The model has also learned which words tend to follow which, and it picks the sentence that
fits both the sound and the language.

That third step explains most of what you will see:

- **Mistakes look plausible.** You will not get random letters. You will get a sensible sentence
  that nobody said.
- **Names, codes and phone numbers go wrong first.** No neighbouring word helps to guess them.
- **Later sounds change earlier words.** "Set a timer for fif" can still go either way, so the best
  guess for a word may flip when the rest of it arrives.
- **Noise can turn into words.** Some recognizers would rather write something than nothing. In one
  study, researchers played sounds without any speech to OpenAI's Whisper, and it
  [wrote text in 40 % of the trials](https://arxiv.org/pdf/2501.11378). This is one reason for
  sending the recognizer only audio with a voice in it, which [chapter 4](../04-vad-preroll/) does.

## Partials, finals, and the end of the turn

A streaming recognizer sends you two kinds of events:

- A **partial** is the best guess so far for the piece it is working on. The next partial for that
  piece *replaces* it.
- A **final** settles that piece. It will not change any more, so you *add* it to what you have.

The piece is called a **segment**, and here is what surprises most people: **a final ends a
segment, and the speaker may well go on**. The recognizer closes a segment when it is sure enough
of the words, or when it hears a short silence. In
[Deepgram's own example](https://developers.deepgram.com/docs/understand-endpointing-interim-results)
someone reads out a credit card number, and the first final arrives in the middle of the digits.

Whether the person has *finished* is a different question. One side speaking and then giving up the
floor is a **turn**, and deciding that a turn is over is called **endpointing**. The recognizer's
finals are one clue for it. The real decision takes the next chapter, and later chapter 8, to get
right.

From chapter 5 on, the text goes to an **agent**, the part of the program that works out an answer.
There are three moments at which you could send it. Take a caller who says "Set a timer for fifty
minutes", takes a breath, and adds "and call it pasta". The recognizer reports:

```text
1000 ms  partial   set a timer for fifteen
2000 ms  partial   set a timer for fifty minutes
2500 ms  FINAL     Set a timer for fifty minutes
3600 ms  partial   and call it past her
4200 ms  FINAL     and call it pasta.
4800 ms            end of turn
```

What should the agent get, and when?

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** A caller says "Set a timer for fifty minutes", takes a breath, and adds "and call
> it pasta". What is the agent asked to do if you act on every partial? On every final?
>
> ```bash
> uv run python docs/teaching/02-transcribe/partial_policy_probe.py
> ```
>
> **Look for:** acting on partials starts a fifteen-minute timer, acting on finals sends two half
> requests, and only the end of the turn gives one whole request.
>
> **Then explain:** Name one thing you can safely do with a partial, and one that has to wait
> until the caller has finished.
<!-- END auto:offline-checkpoint -->

If you act on partials, you start a fifteen-minute timer. If you act on each final, the agent gets
two requests, and the second makes no sense by itself. Only the end of the turn gives you the whole
sentence, which is all the finals joined together. It is also the latest of the three moments, and
that is the trade-off behind half of this course.

| Event | Safe to do | Wait with |
|---|---|---|
| Partial | show it on a screen; notice that someone is speaking; prepare something you can throw away | anything you cannot undo |
| Final | add it to the transcript | answering |
| End of turn | send the joined text to the agent | |

## Prerequisites

- [Chapter 0](../00-hello-audio/) for dBFS, [chapter 1](../01-echo/) for the transport.
- `uv sync --extra quickstart --group dev`, or
  `uv sync --extra quickstart --extra deepgram --group dev` if you want to try Deepgram too.
- `OPENAI_API_KEY`, and `DEEPGRAM_API_KEY` for `--provider deepgram`. Check them with
  `uv run easycat doctor`, or `uv run easycat doctor --env-file .env` if they live in `.env`; in
  that case also add `--env-file .env` after `uv run` in the commands below.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.

The checkpoint, `sound_picture.py` and exercises 1 and 4 need no key, and only exercise 1 of those
needs a microphone.

## Run it

Say the same sentence each time, for example "Book a table for two, at seven", with a short pause
at the comma. Then stay quiet until the script is done.

```bash
uv run python docs/teaching/02-transcribe/batch.py
uv run python docs/teaching/02-transcribe/streaming.py
uv run python docs/teaching/02-transcribe/streaming.py --provider openai
uv run python docs/teaching/02-transcribe/streaming.py --provider deepgram
```

`batch.py` records five seconds and uploads the recording. `streaming.py` sends the audio while you
speak. (`uv run python docs/teaching/02-transcribe/main.py` starts the same script.) What you see
depends on the **provider**, the service that does the recognizing:

| `--provider` | Text appears | Partials | Finals |
|---|---|---|---|
| `openai-realtime` (default) | while you speak | grow by a few letters at a time | one, after the script ends the stream |
| `openai` | after you have finished | all at once with the final | one |
| `deepgram` | while you speak, about [once a second](https://developers.deepgram.com/docs/utterance-end) | are replaced, so words can change | several, also while you speak |

The middle one has a streaming interface, but behind it EasyCat collects the audio and uploads it
at the end. Compare its "Text ready" line with the default's.

Here is an example of a Deepgram run. The words and times are made up to show the layout:

```text
Speak for 5 seconds...
  t+  1151ms  [part ] look a
  t+  2200ms  [FINAL] Book a table for two
  t+  3251ms  [part ] at
  t+  3951ms  [FINAL] at seven.

2 segments: Book a table for two at seven.
Text ready 350 ms after you stopped speaking.
```

## How long until you can use the text

The last line is the number to compare. It starts at your **last sound**, because that is when a
caller starts waiting. A caller cannot know when your script closed the microphone or when a
request was sent.

The script finds the last sound with chapter 0's tool: it takes the loudness of every chunk and
remembers the time of the latest one above -40 dBFS. If your microphone is very quiet, lower
`QUIET_DBFS`; chapter 0's script shows you your own levels.

With the default provider the output has one more line (made-up times again):

```text
Text ready 1781 ms after you stopped speaking.
  1400 ms of that passed before the script closed the microphone.
```

Those are two different kinds of waiting:

```text
                      last sound
                          |
batch      you speak      | quiet | upload and recognize all five seconds | text ready
streaming  you speak      | quiet | finish the last piece | text ready
           (recognition is already running)
```

- **The quiet part** is the script waiting because it does not know that you are done. It simply
  records for five seconds. Every voice agent has this wait in some form, and shortening it is the
  job of endpointing.
- **The part after it** is the recognizer's own. For a recording it grows with the length of the
  recording. For a stream it stays short however long you spoke, because nearly all the work was
  done while you were speaking. That is the main reason voice agents stream.

A user waits for more than text. The time from their last sound to the bot's first sound is the
**voice-to-voice gap**, and it is what people mean when they call a bot slow. "Text ready" is its
first part. The next chapters add the agent and the voice, and every time you will measure from the
same starting point.

## How the code does it

Two things have to happen at the same time. One task sends microphone chunks out, and another waits
for text to come back:

```python
async with asyncio.TaskGroup() as streams:
    streams.create_task(feed_audio())  # microphone -> stt.send_audio(chunk)
    streams.create_task(consume_events())  # stt.events() -> print, collect the finals
```

A single loop that sends a chunk and then waits for text would get stuck: the next text depends on
audio that the loop is not sending while it waits. The `TaskGroup` also ties the two together. If
the connection to the provider is lost for good, the microphone task is stopped too, instead of
recording you for nobody.

`feed_audio()` ends with `await stt.end_stream()`. That tells the provider that no more audio is
coming, so it should finish the last segment now instead of waiting to hear more. With the default
provider this is what produces the final.

`consume_events()` treats the two kinds of events the way the table above says. It prints partials
and forgets them, and it appends finals to `segments`. The transcript is `" ".join(segments)`.

Only `build_stt_config()` differs between providers. Everything after it is the same code, because
all of EasyCat's speech-to-text classes offer the same few methods.

## Your first journal

Both scripts write down what happened while they run, in order and with times. EasyCat calls this
record a **journal**, and the file it is saved in a **bundle**. Each script prints the path at the
end. Open one:

```python
from easycat.debug.testing import load_bundle

b = load_bundle("docs/teaching/02-transcribe/runs/<file>.bundle")
for rec in b.records():
    print(rec["sequence"], rec["name"], rec["data"])
```

From a streaming run you get one `stt.partial` or `stt.final` record for each line you saw, and one
`stt.text_ready` with the wait. On screen you can watch only one run at a time. With journals you
can compare today's run with yesterday's, or find the exact partial where "fifteen" turned into
"fifty". Every chapter from here on writes one, and [chapter 11](../11-journal/) is about reading
them.

## How EasyCat does it

| This chapter | EasyCat | What it prevents |
|---|---|---|
| `segments.append(event.text)`, joined at the end | Finals collect in the turn: `TurnContext.append_stt_segment()` and `transcript_text` in `_turn_context.py` | an agent that answers the first half of a sentence |
| The microphone stays open for five seconds | The turn manager decides when the turn is over, from voice detection and the text | a caller waiting for a fixed timer, or being cut off by one |
| `end_stream()` once, when the time is up | `STTCommitter` in `session/` asks for a final whenever the caller falls silent, and waits only a limited time for it | a turn that hangs because the provider never sends its last final |
| Every chunk is sent, room noise included | Chunks go to the recognizer while a turn is open, starting with a little audio from before it | words invented from background noise |

A few recognizers, such as Deepgram's Flux, also judge when the speaker has finished, and their final
means just that. EasyCat then ends the turn on it. [Chapter 13](../13-swap-providers-and-transports/)
shows how to tell which kind you have.

The lesson scripts name their records `stt.partial` and `stt.final`. EasyCat's own journal writes
`stt_partial` and `stt_final` with an underscore, plus an `stt_segment_final` for each segment that
also holds the text of the turn so far.

## Try breaking it

1. Pause for two seconds in the middle of your sentence, with `--provider deepgram` and then with
   the default. How many finals does each give you, and where?
2. Say nothing at all and only rustle some paper. Does any text appear?
3. In `streaming.py`, set `QUIET_DBFS` to `-70.0`. What happens to "text ready", and what is the
   script now counting as your voice?

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You can turn speech into text, but only because you agreed to speak for exactly five seconds. A
real caller makes no such promise. [Chapter 3](../03-parrot-naive/) removes the fixed time, waits
for a silence instead, and gives the program a voice to answer with. You will quickly find out how
hard "they have finished" is to decide.

## What changed in the code

- Chunks from the microphone go to `stt.send_audio()` instead of `transport.send_audio()`.
- A second task reads events from the recognizer while the first is still sending.
- `loudness_dbfs()` and `Clock` measure the wait from your last sound.
- An `AsyncExitStack` closes whatever has been opened, in reverse order, even if a later step
  fails.
- A journal records every event, and `write_bundle()` saves it even when the run fails.

<!-- BEGIN auto:diff prev=01-echo prev_src=main.py src=streaming.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>01-echo/main.py</code></summary>

```diff
--- docs/teaching/01-echo/main.py
+++ docs/teaching/02-transcribe/streaming.py
@@ -1,85 +1,261 @@
-"""Chapter 1 — Echo.
-
-Mic → speaker, continuously, through EasyCat's ``Transport`` protocol.
-Runs until Ctrl-C.
-
-Dependency:
-    uv sync --extra local --group dev
-
-Run, with headphones on:
-    uv run python docs/teaching/01-echo/main.py
-    uv run python docs/teaching/01-echo/main.py --delay-ms 500
+"""Chapter 2 — streaming transcription.
+
+Send microphone audio to a speech-to-text (STT) provider while you talk,
+and print partial and final transcripts as they arrive. Then print how
+long after your last sound the text was ready. Writes a debug bundle to
+``runs/``.
+
+Dependencies:
+    uv sync --extra quickstart --group dev
+    uv sync --extra quickstart --extra deepgram --group dev  # for --provider deepgram
+    export OPENAI_API_KEY=...
+    export DEEPGRAM_API_KEY=...  # for --provider deepgram
+    uv run easycat doctor
+    uv run easycat doctor --env-file .env         # if keys live in .env
+    uv run easycat doctor --env-file .env --json  # for parseable checks
+    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
+
+Run:
+    uv run python docs/teaching/02-transcribe/streaming.py
+    uv run python docs/teaching/02-transcribe/streaming.py --provider openai
+    uv run python docs/teaching/02-transcribe/streaming.py --provider deepgram
 """

 from __future__ import annotations

 import argparse
 import asyncio
-import collections
-import logging
-from collections.abc import AsyncIterator
+import math
+import os
+import time
+import types
+from contextlib import AsyncExitStack
+from dataclasses import dataclass
+from pathlib import Path
+
+import numpy as np

 from easycat import LocalTransportConfig
-from easycat.audio_format import AudioChunk
+from easycat.audio_format import PCM16_MONO_24K
+from easycat.debug.export import export_debug_bundle
+from easycat.events import EventBus, STTEventType
+from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
+from easycat.runtime.capabilities import close_if_supported
+from easycat.stt.factory import STTProviderConfig, create_stt_provider
 from easycat.transports.local import LocalTransport

-
-async def echo(transport, delay_ms: float = 0) -> tuple[int, int]:
-    """Send every chunk that comes from the microphone to the speaker.
-
-    ``receive_audio()`` hands over a chunk as soon as the microphone has
-    filled one, and lets everything else run while it waits.
-    ``send_audio()`` puts a chunk in line for the speaker and returns at
-    once. It answers ``False`` if the line was full and audio was dropped.
-    """
-    audio = transport.receive_audio()
-    if delay_ms:
-        audio = delayed(audio, delay_ms)
-
-    accepted = dropped = 0
-    async for chunk in audio:
-        if await transport.send_audio(chunk):
-            accepted += 1
-        else:
-            dropped += 1
-    return accepted, dropped
-
-
-async def delayed(audio: AsyncIterator[AudioChunk], delay_ms: float) -> AsyncIterator[AudioChunk]:
-    """Hold each chunk back until ``delay_ms`` of newer audio has arrived."""
-    held: collections.deque[AudioChunk] = collections.deque()
-    async for chunk in audio:
-        held.append(chunk)
-        if sum(waiting.duration_ms for waiting in held) > delay_ms:
-            yield held.popleft()
-
-
-async def watch_queue(transport: LocalTransport) -> None:
-    """Once a second, print how much audio is in line for the speaker."""
-    while True:
-        await asyncio.sleep(1)
-        print(f"  {transport.pending_playout_ms():4.0f} ms of audio is waiting for the speaker")
-
-
-async def main(delay_ms: float) -> None:
-    print("Wear headphones. On speakers, the echo feeds itself and howls.")
-    transport = LocalTransport(LocalTransportConfig())
-    await transport.connect()
-    print("Echoing mic to speakers. Ctrl-C to stop.")
-    watcher = asyncio.create_task(watch_queue(transport))
+DURATION_S = 5
+QUIET_DBFS = -40.0  # anything louder counts as your voice (chapter 0 explains dBFS)
+RUNS_DIR = Path(__file__).parent / "runs"
+PROVIDERS = ("openai-realtime", "openai", "deepgram")
+PROVIDER_ENV_VARS = {
+    "openai-realtime": "OPENAI_API_KEY",
+    "openai": "OPENAI_API_KEY",
+    "deepgram": "DEEPGRAM_API_KEY",
+}
+PROVIDER_TIMING = {
+    "openai-realtime": "during_audio",
+    "openai": "after_stream_end",
+    "deepgram": "during_audio",
+}
+
+
+@dataclass
+class Clock:
+    """The moments that decide how long the user waits, in monotonic seconds."""
+
+    started: float
+    last_sound: float | None = None
+    mic_closed: float | None = None
+    text_ready: float | None = None
+
+    def ms_after_last_sound(self, moment: float | None) -> float | None:
+        if moment is None or self.last_sound is None:
+            return None
+        return (moment - self.last_sound) * 1000
+
+
+def build_stt_config(provider: str) -> STTProviderConfig:
+    """Look up the provider's API key and settings."""
+    if provider not in PROVIDER_ENV_VARS:
+        choices = ", ".join(PROVIDERS)
+        raise ValueError(f"Unknown STT provider {provider!r}; choose one of: {choices}")
+
+    env_var = PROVIDER_ENV_VARS[provider]
+    api_key = os.getenv(env_var)
+    if not api_key:
+        raise SystemExit(f"Set {env_var} in your environment first.")
+
+    params = None
+    if provider == "deepgram":
+        # Ask Deepgram for the rate the microphone already uses, so nothing
+        # has to be resampled on the way.
+        params = {
+            "sample_rate": PCM16_MONO_24K.sample_rate,
+            "event_bus": EventBus(),
+        }
+
+    return STTProviderConfig(provider=provider, api_key=api_key, params=params)
+
+
+def loudness_dbfs(pcm: bytes) -> float:
+    """Chapter 0's measurement: 0 is full scale, silence is about -90."""
+    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
+    rms = math.sqrt(float(np.mean(samples**2))) if samples.size else 0.0
+    return 20 * math.log10(max(rms, 1.0) / 32_768)
+
+
+async def run_streaming(
+    stt,
+    transport,
+    journal: InMemoryRingBuffer,
+    session_id: str,
+    *,
+    duration_s: float = DURATION_S,
+) -> str:
+    """Transcribe ``duration_s`` of microphone audio and return the whole text."""
+    # Each cleanup is registered the moment there is something to clean up, and
+    # runs in reverse order: end the stream, close the provider, close the mic.
+    async with AsyncExitStack() as resources:
+        resources.push_async_callback(transport.disconnect)
+        resources.push_async_callback(close_if_supported, stt)
+        await transport.connect()
+
+        await stt.start_stream()
+        resources.push_async_callback(stt.end_stream)
+
+        clock = Clock(started=time.monotonic())
+        segments: list[str] = []
+        print(f"Speak for {duration_s:g} seconds...")
+
+        async def feed_audio() -> None:
+            """Send microphone chunks to STT until the time is up."""
+            async for chunk in transport.receive_audio():
+                await stt.send_audio(chunk)
+                now = time.monotonic()
+                if loudness_dbfs(chunk.data) > QUIET_DBFS:
+                    clock.last_sound = now
+                if now - clock.started >= duration_s:
+                    break
+            clock.mic_closed = time.monotonic()
+            # "No more audio is coming." The provider now finishes its last
+            # segment. OpenAI's upload API only starts working at this point.
+            await stt.end_stream()
+
+        async def consume_events() -> None:
+            """Print each partial and final as it arrives, and keep the finals."""
+            async for event in stt.events():
+                now = time.monotonic()
+                offset_ms = (now - clock.started) * 1000
+                kind = "FINAL" if event.type == STTEventType.FINAL else "part "
+                print(f"  t+{offset_ms:6.0f}ms  [{kind}] {event.text}")
+                if event.type == STTEventType.FINAL:
+                    # One final is one finished segment. Several can arrive.
+                    segments.append(event.text)
+                    clock.text_ready = now
+                journal.append(
+                    kind=JournalRecordKind.EVENT,
+                    name=f"stt.{event.type.value}",
+                    session_id=session_id,
+                    data={
+                        "stage": "stt",
+                        "event_type": event.type.value,
+                        "text": event.text,
+                        "offset_ms": offset_ms,  # since the microphone opened
+                        "t_ms": now * 1000,  # the clock later chapters use
+                    },
+                )
+
+        # Both run at once: text comes back while audio is still going out.
+        # If one fails, the group stops the other before cleanup begins.
+        async with asyncio.TaskGroup() as streams:
+            streams.create_task(feed_audio())
+            streams.create_task(consume_events())
+
+        text = " ".join(segments)
+        report_wait(clock, text, len(segments), journal, session_id)
+        return text
+
+
+def report_wait(
+    clock: Clock,
+    text: str,
+    segment_count: int,
+    journal: InMemoryRingBuffer,
+    session_id: str,
+) -> None:
+    """Print and journal how long the text took, counted from the last sound."""
+    wait_ms = clock.ms_after_last_sound(clock.text_ready)
+    open_ms = clock.ms_after_last_sound(clock.mic_closed)
+    plural = "" if segment_count == 1 else "s"
+    print(f"\n{segment_count} segment{plural}: {text or '<nothing recognized>'}")
+    if wait_ms is None or open_ms is None:
+        print(f"No text, or no sound above {QUIET_DBFS:g} dBFS. Is the right microphone selected?")
+    elif wait_ms < 0:
+        print("The text was ready before the last loud sound. Something was still making noise.")
+    else:
+        print(f"Text ready {wait_ms:.0f} ms after you stopped speaking.")
+        if wait_ms > open_ms:
+            print(f"  {open_ms:.0f} ms of that passed before the script closed the microphone.")
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="stt.text_ready",
+        session_id=session_id,
+        data={
+            "stage": "stt",
+            "text": text,
+            "segments": segment_count,
+            "last_sound_to_text_ms": wait_ms,
+            "last_sound_to_mic_closed_ms": open_ms,
+        },
+    )
+
+
+def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
+    """Save the journal. Called from ``finally``: a failed run is the one to read."""
+    RUNS_DIR.mkdir(exist_ok=True)
+    path = RUNS_DIR / f"{session_id}.bundle"
+    export_debug_bundle(types.SimpleNamespace(journal=journal), path, overwrite=True)
+    print(f"\nWrote bundle → {path}")
+
+
+async def main(provider: str = PROVIDERS[0]) -> None:
+    config = build_stt_config(provider)
+    session_id = f"ch02-streaming-{provider}-{int(time.time())}"
+
+    journal = InMemoryRingBuffer(capacity=10_000)
+    # Only the config differs between providers. The code that sends audio and
+    # reads events is the same for all of them.
+    stt = create_stt_provider(config)
+    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))
+
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="stt.provider.selected",
+        session_id=session_id,
+        data={
+            "provider": provider,
+            "credential_env": PROVIDER_ENV_VARS[provider],
+            "event_timing": PROVIDER_TIMING[provider],
+        },
+    )
+
     try:
-        accepted, dropped = await echo(transport, delay_ms)
-        print(f"Echo stream ended: accepted={accepted}, dropped={dropped}")
+        await run_streaming(stt, transport, journal, session_id)
     finally:
-        watcher.cancel()
-        await transport.disconnect()
+        write_bundle(journal, session_id)
+
+
+def parse_args() -> argparse.Namespace:
+    parser = argparse.ArgumentParser(description=__doc__)
+    parser.add_argument(
+        "--provider",
+        choices=PROVIDERS,
+        default=PROVIDERS[0],
+        help="openai-realtime and deepgram answer while you speak; openai answers afterwards.",
+    )
+    return parser.parse_args()


 if __name__ == "__main__":
-    logging.basicConfig()  # EasyCat keeps its warnings to itself unless logging is set up
-    parser = argparse.ArgumentParser(description="Echo the microphone to the speaker.")
-    parser.add_argument("--delay-ms", type=float, default=0, help="extra delay before playback")
-    try:
-        asyncio.run(main(parser.parse_args().delay_ms))
-    except KeyboardInterrupt:
-        pass
+    asyncio.run(main(parse_args().provider))
```

</details>
<!-- END auto:diff -->
