# Chapter 3 — Parrot, the Naive Way

<!-- BEGIN auto:navigation -->
**Progress: 4 of 16** · [← Chapter 2 — Transcribe](../02-transcribe/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 4 — VAD + Pre-roll →](../04-vad-preroll/)
<!-- END auto:navigation -->

> A bot that repeats what you say. To do that it has to know when you have finished, and this
> chapter shows why a simple silence timer cannot tell.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 1 — Echo (optional, one minute)</summary>

Answer from memory, then run the check:

Chunks are 20 ms long, and now and then one arrives up to 48 ms late. How many should the
speaker collect before it starts, so that you never hear a gap? What does that cost?

```bash
uv run python docs/teaching/01-echo/buffer_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## When has someone finished talking?

You now have a program that turns speech into text while you talk. Give it a voice and it becomes a
parrot: you say something, it says it back. That leaves one question, and it turns out to be a hard
one: **when should the parrot start?**

A chat window has an Enter key. A microphone has nothing like it. Sound keeps arriving, and at some
point the bot has to decide "that was all of it, my turn". Making that decision is called
**endpointing**.

The obvious plan is a timer. Speech recognition (STT) sends new text while you talk. When you stop
talking, new text stops coming. So wait until nothing new has arrived for half a second, then repeat
the last thing you got:

```text
you say     "what time is it"
STT sends       what   what time   what time is it
timer                                              |---- 500 ms ----| parrot speaks
```

It sounds reasonable. Let us build it and listen.

## Prerequisites

- [Chapter 2](../02-transcribe/), for partial and final transcripts.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Check them with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if they live in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.

No keys or no microphone? Skip to [What goes wrong](#what-goes-wrong). That part and everything
after it runs offline.

## Run it

Wear headphones. Nothing removes the parrot's voice from the microphone yet, so on speakers it hears
itself and answers itself.

```bash
uv run python docs/teaching/03-parrot-naive/main.py
```

Say these, one at a time, and let the parrot finish in between:

1. "What time is it?"
2. "The capital of France is... uh... Paris."
3. "I was thinking... we should order pizza."
4. Any long sentence, spoken without stopping.

Every line on the screen is a piece of text from STT, or the parrot speaking. Expect it to interrupt
you, to repeat itself and to lose words. Stop it with Ctrl-C.

## How the parrot talks

Before the failures, a word about the new part. **Text to speech** (TTS) turns a string into audio
chunks, and it does two jobs on the way.

First it works out what the text *says*. "Dr. Lee, 123 King Ave" has to become "Doctor Lee, one
twenty-three King Avenue", while in "123 pages" the same digits are read as "one hundred
twenty-three". This is called normalisation, and it is where wrong readings of prices, dates and
codes come from.

Then it works out how it *sounds*: where the voice rises, which word gets the stress, where to
breathe. That is called prosody, and it depends on the whole sentence. "You're coming" and "You're
coming?" differ only at the end of the text, but they differ in melody well before the last sound.
Keep that in mind for chapter 6, where we will want to start speaking before the sentence is
complete.

TTS does not have to finish before you hear anything. The service sends audio while it is still
making the rest, so a reply has several moments that are easy to mix up. The numbers here are
invented, but the order is always the same:

```text
   0 ms   text sent to the TTS service
 200 ms   first piece of sound arrives      the listener's wait ends here
 700 ms   last piece of sound arrives       speak() returns
1900 ms   the speaker has played it all     the bot is audibly finished
```

The moment the first piece arrives is called **first audio**, and how soon it comes decides how
quick the bot feels. [Twilio's latency
guide](https://www.twilio.com/en-us/blog/developers/best-practices/guide-core-latency-ai-voice-agents)
aims for 100 ms and treats 250 ms as the limit. The last two moments are far apart because TTS makes
sound faster than a person can listen to it. The finished audio waits in a queue in front of the
speaker.

In the script all of this is one call, `speak(transport, text)`. It sends the text to OpenAI, hands
each chunk to the transport as it arrives, and returns once the last one is in the queue. A long reply
would overflow that queue ([chapter 1](../01-echo/) shows how), so `speak()` stays at most about 5
seconds ahead of the speaker.

## What goes wrong

Here is the whole decision, from
<!-- auto:linkhash src=main.py symbol=parrot_events -->[`parrot_events`](./main.py#L49-L82) with the
printing and record-keeping removed:

```python
last_text = ""
while True:
    try:
        item = await asyncio.wait_for(ev_queue.get(), timeout=SILENCE_TIMEOUT_S)
    except TimeoutError:
        if last_text:
            await speak(transport, last_text)
            last_text = ""
        continue
    last_text = item.text  # keep only the newest text
```

You can watch it fail without a microphone. This script feeds the real loop four scripted
conversations:

```bash
uv run python docs/teaching/03-parrot-naive/parrot_failures_probe.py
```

**It mistakes a pause for the end.**

```text
1. A pause in the middle. You say: The capital of France is... uh... Paris.
  t+   600ms  [part ] the capital of
  t+  1000ms  [part ] the capital of France is
  t+  1300ms  [FINAL] the capital of France is
  t+  1800ms  PARROT → 'the capital of France is'
  t+  2600ms  [part ] Paris
  t+  2800ms  [FINAL] Paris
  t+  3300ms  PARROT → 'Paris'
```

You were searching for a word, and the parrot took the floor. You did say "uh" during that second,
but the timer never saw it: Deepgram [leaves out "uh" and
"um"](https://developers.deepgram.com/docs/filler-words) unless you ask for them. The very sound
people make to say "I'm not done" is thrown away before it reaches the timer.

**It fires while you are still talking.**

```text
2. No pause at all, with STT updates one second apart.
  t+  1000ms  [part ] I would like
  t+  1500ms  PARROT → 'I would like'
  t+  2000ms  [part ] I would like to order a
  t+  2500ms  PARROT → 'I would like to order a'
  t+  3000ms  [part ] I would like to order a large pizza with
  t+  3500ms  PARROT → 'I would like to order a large pizza with'
```

This speaker never paused. The timer is supposed to measure silence, but what it measures is the
time between *text messages*, and those come when the recognizer has something to report. Deepgram
says it typically sends them [about once a
second](https://developers.deepgram.com/docs/utterance-end). Any timer shorter than that will fire
in the middle of a sentence.

**It says the same thing twice.**

```text
3. One short question, and its final arrives late.
  t+   400ms  [part ] what time is it
  t+   900ms  PARROT → 'what time is it'
  t+  1200ms  [FINAL] what time is it
  t+  1700ms  PARROT → 'what time is it'
```

The parrot spoke on the partial. Then the final arrived with the same words, looked like new text,
and started the timer again. Chapter 2's rule was to act on a partial only if you can take it back,
and speech cannot be taken back.

**It loses the first half.**

```text
4. One sentence that STT delivers as two finished segments.
  t+   400ms  [part ] the capital of
  t+   700ms  [FINAL] the capital of France is
  t+  1000ms  [part ] Paris
  t+  1200ms  [FINAL] Paris
  t+  1700ms  PARROT → 'Paris'
```

A final ends a *segment*, and one turn can contain several. Each one holds only its own words. The
loop keeps the newest text, so the second segment replaced the first.

Cases 3 and 4 are ordinary bugs. Collect the finals, ignore the partials, and they are gone. Case 2
gets better too, until a long sentence produces a final halfway through. Exercise 4 asks you to try
it. Case 1 stays exactly as it was. However carefully you handle the text, the timer still cannot
tell a pause from an ending.

## Why no timeout works

Your first thought may be to turn the timer up. Suppose we give it the best conditions we can: STT
that sends an update every 100 ms, so that every gap really is a pause. Then we run ten ordinary
turns through the loop, from "yes" to "my number is 415... 555... 0199", with five different
timeouts.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** A bot replies when it has heard nothing new for 500 ms. Ten people each take one
> ordinary turn. How many get cut off? How long would the bot have to wait before nobody is, and
> who pays for that?
>
> ```bash
> uv run python docs/teaching/03-parrot-naive/timeout_policy_probe.py
> ```
>
> **Look for:** 500 ms cuts off 5 of 10; 1,500 ms cuts off nobody and makes every single turn
> wait 1.5 s.
>
> **Then explain:** Say which of the two mistakes you would rather make on a support line, and
> why no number avoids both.
<!-- END auto:offline-checkpoint -->

This is what it prints:

```json
[
  {"timeout_ms": 200, "turns_cut_short": "7 of 10", "wait_after_every_turn_ms": 200},
  {"timeout_ms": 500, "turns_cut_short": "5 of 10", "wait_after_every_turn_ms": 500},
  {"timeout_ms": 700, "turns_cut_short": "2 of 10", "wait_after_every_turn_ms": 700},
  {"timeout_ms": 1000, "turns_cut_short": "1 of 10", "wait_after_every_turn_ms": 1000},
  {"timeout_ms": 1500, "turns_cut_short": "0 of 10", "wait_after_every_turn_ms": 1500}
]
```

The pauses are made up, and the pattern does not depend on them. A short timer cuts people off. A
long timer is polite, and makes *everybody* wait on *every* turn, including the person who only said
"yes". Whatever number you pick, a pause one step longer will break it.

The wait also comes on top of everything else. After the timer fires, the TTS still needs its 100 to
250 ms, and from chapter 5 on there is a language model in between. Well-built voice agents answer
in [about 1.1 to 1.4 seconds](../how-voice-agents-work.md), everything included. A 1.5 second timer
has spent more than that before the bot has started to work.

People manage this without any timer. In a study of ten languages, answers to questions came [about
208 ms after the question ended](https://pmc.ncbi.nlm.nih.gov/articles/PMC2705608/) on average. Yet
getting even a single word ready to say [takes about 600
ms](https://pmc.ncbi.nlm.nih.gov/articles/PMC4464110/). So a listener cannot be waiting for silence.
They hear where the sentence is going, notice when it sounds complete, and have their answer ready
by the time you stop.

That tells us what the timer lacks. A half-second gap after "the capital of France is" and a
half-second gap after "what time is it" have the same length and mean opposite things. The
difference is in the words and in the voice, and the length of the gap contains neither.

A better bot can listen to more than the gap:

| What it watches | What that tells it | Where |
|---|---|---|
| when text messages arrive | very little, as you just heard | this chapter |
| the sound itself | whether anyone is speaking right now | [chapter 4](../04-vad-preroll/) |
| the words and the tone | whether the sentence sounds finished | [chapter 8](../08-smart-turn/) |

## Find it in the recording

`main.py` saves everything it saw to `runs/` when you stop it, and prints the path.
`inspect_timeout.py` reads that file and lists each time the parrot spoke, with the text that
started the timer and what arrived afterwards. If you have no recording of your own, let the replay
make one:

```bash
uv run python docs/teaching/03-parrot-naive/parrot_failures_probe.py --save
uv run python docs/teaching/03-parrot-naive/inspect_timeout.py \
  docs/teaching/03-parrot-naive/runs/ch03-case-1.bundle
```

For the France sentence it reports, shortened here:

```text
trigger_record             stt.final   1300 ms   "the capital of France is"
fire                       parrot.fire 1800 ms   "the capital of France is"
next_partial               stt.partial 2600 ms   "Paris"
post_fire_ingress_gap_ms   800
```

The last line is the mistake in one number: the rest of your sentence arrived 800 ms after the
parrot had decided you were done. In a complaint about a real bot that "keeps interrupting", this is
the pattern to look for.

## How EasyCat does it

EasyCat also waits 500 ms by default. It starts the clock from something else:

| The parrot | EasyCat | What that prevents |
|---|---|---|
| times the gap between text messages | `TurnManager` in `turn_manager.py` starts its timer when the voice detector stops hearing speech | firing in the middle of a sentence |
| speaks, then finds out you were not done | while the timer runs the turn is only *paused*; if speech comes back in time, the timer is cancelled and the turn goes on | splitting one sentence at a short pause |
| keeps the newest text | `TurnContext.transcript_text` in `_turn_context.py` joins the segments of a turn | losing the first half |
| speaks on a partial | the agent runs once the turn has ended | saying things twice |
| is done with a reply once it is in the queue | the session counts the bot as speaking until you have heard the last sound | missing your interruption, and talking on, because the bot thinks it has finished |
| always waits the same time | 200 ms after a final that ends in `.`, `!` or `?`, and optionally a model that judges whether the sentence sounds finished | everyone paying for the slowest speaker |

A long enough thinking pause still splits a turn in EasyCat's default setup. Chapter 8 is about
that.

## Try breaking it

- **Set `SILENCE_TIMEOUT_S = 0.2`** in `main.py` and speak normally. Then set it to `2.0` and hold a
  conversation. The first feels rude and the second feels like a bad satellite line.
- **Read a phone number aloud** the way you would to a person, in groups. Which timeout survives it?
- **Take the headphones off** and turn the volume up. The parrot hears itself, repeats itself, and
  hears that. Ctrl-C ends it. Chapter 10 fixes it properly.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

The parrot's timer never listened to the microphone. It only saw the text that came out of STT. In
[chapter 4](../04-vad-preroll/) we go back to the sound and use a small model that says, about
thirty times a second, whether somebody is speaking. That fixes the parrot that talks over a fluent
speaker, and it creates a new problem with the first syllable of every sentence.

## What changed in the code

- `speak()` gives the program a voice.
- Two tasks share a queue: `listen_stt` puts in every STT event with its arrival time, and
  `parrot_events` takes them out and runs the timer.
- A third task keeps feeding the microphone to STT, even while the parrot talks.
- STT is Deepgram, because this chapter needs partials while you are still speaking.
- `inspect_timeout.py`, `parrot_failures_probe.py` and `timeout_policy_probe.py` are new.

<!-- BEGIN auto:diff prev=02-transcribe prev_src=streaming.py src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>02-transcribe/streaming.py</code></summary>

```diff
--- docs/teaching/02-transcribe/streaming.py
+++ docs/teaching/03-parrot-naive/main.py
@@ -1,122 +1,261 @@
-"""Chapter 2 — streaming transcription.
-
-Send microphone audio to a speech-to-text (STT) provider while you talk,
-and print partial and final transcripts as they arrive. Then print how
-long after your last sound the text was ready. Writes a debug bundle to
-``runs/``.
+"""Chapter 3 — Parrot, the naive way.
+
+A bot that says back whatever it thinks you just said. It decides that you have
+finished when no new text has arrived from STT for half a second. That rule is
+broken on purpose, in more ways than it looks.
+
+Run it, wear headphones, and say "The capital of France is... uh... Paris":
+
+    uv run python docs/teaching/03-parrot-naive/main.py

 Dependencies:
-    uv sync --extra quickstart --group dev
-    uv sync --extra quickstart --extra deepgram --group dev  # for --provider deepgram
-    export OPENAI_API_KEY=...
-    export DEEPGRAM_API_KEY=...  # for --provider deepgram
+    uv sync --extra quickstart --extra deepgram --group dev
+    export OPENAI_API_KEY=...      # OpenAI TTS
+    export DEEPGRAM_API_KEY=...    # mid-speech STT partials
     uv run easycat doctor
     uv run easycat doctor --env-file .env         # if keys live in .env
     uv run easycat doctor --env-file .env --json  # for parseable checks
     Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
-
-Run:
-    uv run python docs/teaching/02-transcribe/streaming.py
-    uv run python docs/teaching/02-transcribe/streaming.py --provider openai
-    uv run python docs/teaching/02-transcribe/streaming.py --provider deepgram
 """

 from __future__ import annotations

-import argparse
 import asyncio
-import math
 import os
 import time
 import types
 from contextlib import AsyncExitStack
-from dataclasses import dataclass
 from pathlib import Path
-
-import numpy as np

 from easycat import LocalTransportConfig
 from easycat.audio_format import PCM16_MONO_24K
 from easycat.debug.export import export_debug_bundle
-from easycat.events import EventBus, STTEventType
+from easycat.events import Error, EventBus, STTEvent, STTEventType
+from easycat.recipes import speak
 from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
 from easycat.runtime.capabilities import close_if_supported
 from easycat.stt.factory import STTProviderConfig, create_stt_provider
 from easycat.transports.local import LocalTransport

-DURATION_S = 5
-QUIET_DBFS = -40.0  # anything louder counts as your voice (chapter 0 explains dBFS)
+SILENCE_TIMEOUT_S = 0.5  # no new text for this long means "you have finished"
 RUNS_DIR = Path(__file__).parent / "runs"
-PROVIDERS = ("openai-realtime", "openai", "deepgram")
-PROVIDER_ENV_VARS = {
-    "openai-realtime": "OPENAI_API_KEY",
-    "openai": "OPENAI_API_KEY",
-    "deepgram": "DEEPGRAM_API_KEY",
-}
-PROVIDER_TIMING = {
-    "openai-realtime": "during_audio",
-    "openai": "after_stream_end",
-    "deepgram": "during_audio",
-}
-
-
-@dataclass
-class Clock:
-    """The moments that decide how long the user waits, in monotonic seconds."""
-
-    started: float
-    last_sound: float | None = None
-    mic_closed: float | None = None
-    text_ready: float | None = None
-
-    def ms_after_last_sound(self, moment: float | None) -> float | None:
-        if moment is None or self.last_sound is None:
-            return None
-        return (moment - self.last_sound) * 1000
-
-
-def build_stt_config(provider: str) -> STTProviderConfig:
-    """Look up the provider's API key and settings."""
-    if provider not in PROVIDER_ENV_VARS:
-        choices = ", ".join(PROVIDERS)
-        raise ValueError(f"Unknown STT provider {provider!r}; choose one of: {choices}")
-
-    env_var = PROVIDER_ENV_VARS[provider]
-    api_key = os.getenv(env_var)
-    if not api_key:
-        raise SystemExit(f"Set {env_var} in your environment first.")
-
-    params = None
-    if provider == "deepgram":
-        # Ask Deepgram for the rate the microphone already uses, so nothing
-        # has to be resampled on the way.
-        params = {
-            "sample_rate": PCM16_MONO_24K.sample_rate,
-            "event_bus": EventBus(),
-        }
-
-    return STTProviderConfig(provider=provider, api_key=api_key, params=params)
-
-
-def loudness_dbfs(pcm: bytes) -> float:
-    """Chapter 0's measurement: 0 is full scale, silence is about -90."""
-    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
-    rms = math.sqrt(float(np.mean(samples**2))) if samples.size else 0.0
-    return 20 * math.log10(max(rms, 1.0) / 32_768)
-
-
-async def run_streaming(
+SESSION_ID = f"ch03-parrot-{int(time.time())}"
+STTQueueItem = tuple[int, STTEvent, float] | None
+
+
+# ── The parrot. This is the chapter. ──────────────────────────────
+
+
+async def parrot_events(
+    transport,
+    ev_queue: asyncio.Queue[STTQueueItem],
+    journal: InMemoryRingBuffer,
+    start: float,
+) -> None:
+    """Say the latest text back whenever STT has been silent for the timeout."""
+    last_text = ""
+    while True:
+        try:
+            item = await asyncio.wait_for(ev_queue.get(), timeout=SILENCE_TIMEOUT_S)
+        except TimeoutError:
+            if last_text:
+                record_fire(journal, text=last_text, offset_ms=(time.monotonic() - start) * 1000)
+                await speak_and_record(transport, journal, last_text, start)
+                last_text = ""
+            continue
+        if item is None:  # the STT stream has ended
+            break
+        event_id, event, received_offset_ms = item
+        # Acting on a partial breaks chapter 2's rule. Keeping only the newest
+        # text breaks another one. Both are on purpose.
+        last_text = event.text
+        offset_ms = (time.monotonic() - start) * 1000
+        kind = "FINAL" if event.type == STTEventType.FINAL else "part "
+        print(f"  t+{offset_ms:6.0f}ms  [{kind}] {event.text}")
+        record_stt_consumed(
+            journal,
+            event_id=event_id,
+            event=event,
+            received_offset_ms=received_offset_ms,
+            consumed_offset_ms=offset_ms,
+            queue_depth=ev_queue.qsize(),
+        )
+
+
+async def speak_and_record(
+    transport, journal: InMemoryRingBuffer, text: str, start: float
+) -> None:
+    """Turn text into sound, queue it for the speaker, and note what was queued."""
+    accepted_chunks, rejected_chunks = await speak(transport, text)
+    record_delivery(
+        journal,
+        text=text,
+        accepted_chunks=accepted_chunks,
+        rejected_chunks=rejected_chunks,
+        offset_ms=(time.monotonic() - start) * 1000,
+    )
+
+
+async def feed_audio(stt, transport) -> None:
+    """Microphone to STT, all the time, even while the parrot is talking."""
+    async for chunk in transport.receive_audio():
+        await stt.send_audio(chunk)
+
+
+async def listen_stt(
+    stt,
+    ev_queue: asyncio.Queue[STTQueueItem],
+    journal: InMemoryRingBuffer,
+    start: float,
+    provider_errors: list[BaseException] | None = None,
+) -> None:
+    """Move STT events to the parrot's queue, noting when each one arrived."""
+    event_id = 0
+    async for event in stt.events():
+        event_id += 1
+        received_offset_ms = (time.monotonic() - start) * 1000
+        record_stt_received(
+            journal,
+            event_id=event_id,
+            event=event,
+            offset_ms=received_offset_ms,
+            queue_depth=ev_queue.qsize(),
+        )
+        await ev_queue.put((event_id, event, received_offset_ms))
+    # A lost connection also ends this stream, and its Error event is delivered by
+    # a task that has not run yet. Let it run, so a failure is not mistaken for a
+    # normal end.
+    await asyncio.sleep(0)
+    if provider_errors:
+        raise provider_errors[-1]
+    await ev_queue.put(None)
+
+
+# ── Journal records, read back by inspect_timeout.py ──────────────
+
+
+def record_stt_received(
+    journal: InMemoryRingBuffer,
+    *,
+    event_id: int,
+    event: STTEvent,
+    offset_ms: float,
+    queue_depth: int,
+) -> None:
+    """Record when an STT event reached this process."""
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="stt.received",
+        session_id=SESSION_ID,
+        data={
+            "stage": "stt",
+            "event_id": event_id,
+            "event_type": event.type.value,
+            "text": event.text,
+            "offset_ms": offset_ms,
+            "queue_depth_before_put": queue_depth,
+        },
+    )
+
+
+def record_stt_consumed(
+    journal: InMemoryRingBuffer,
+    *,
+    event_id: int,
+    event: STTEvent,
+    received_offset_ms: float,
+    consumed_offset_ms: float,
+    queue_depth: int,
+) -> None:
+    """Record when the parrot got round to reading it (late, if it was speaking)."""
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name=f"stt.{event.type.value}",
+        session_id=SESSION_ID,
+        data={
+            "stage": "stt",
+            "event_id": event_id,
+            "event_type": event.type.value,
+            "text": event.text,
+            "offset_ms": consumed_offset_ms,
+            "received_offset_ms": received_offset_ms,
+            "consumer_lag_ms": consumed_offset_ms - received_offset_ms,
+            "queue_depth_after_get": queue_depth,
+        },
+    )
+
+
+def record_fire(journal: InMemoryRingBuffer, *, text: str, offset_ms: float) -> None:
+    """Record the moment the parrot decided that you had finished."""
+    print(f"  t+{offset_ms:6.0f}ms  PARROT → {text!r}")
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="parrot.fire",
+        session_id=SESSION_ID,
+        data={
+            "stage": "parrot",
+            "committed_text": text,
+            "silence_timeout_s": SILENCE_TIMEOUT_S,
+            "offset_ms": offset_ms,
+        },
+    )
+
+
+def record_delivery(
+    journal: InMemoryRingBuffer,
+    *,
+    text: str,
+    accepted_chunks: int,
+    rejected_chunks: int,
+    offset_ms: float,
+) -> None:
+    """Record how much of the reply the transport took. Chapter 9 uses this."""
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="parrot.delivery",
+        session_id=SESSION_ID,
+        data={
+            "stage": "parrot",
+            "committed_text": text,
+            "accepted_chunks": accepted_chunks,
+            "rejected_chunks": rejected_chunks,
+            "offset_ms": offset_ms,
+        },
+    )
+    if rejected_chunks:
+        print(
+            "  transport rejected "
+            f"{rejected_chunks}/{accepted_chunks + rejected_chunks} audio chunks"
+        )
+
+
+# ── Starting and stopping cleanly. Skip this on a first read. ─────
+
+
+class ParrotEventStreamEndedError(RuntimeError):
+    """Tells the TaskGroup that the STT stream ended, so the microphone task can stop."""
+
+
+async def stop_when_parrot_ends(
+    transport,
+    ev_queue: asyncio.Queue[STTQueueItem],
+    journal: InMemoryRingBuffer,
+    start: float,
+) -> None:
+    """When the STT stream ends, stop the microphone task too."""
+    await parrot_events(transport, ev_queue, journal, start)
+    raise ParrotEventStreamEndedError
+
+
+async def run_parrot(
     stt,
     transport,
     journal: InMemoryRingBuffer,
-    session_id: str,
-    *,
-    duration_s: float = DURATION_S,
-) -> str:
-    """Transcribe ``duration_s`` of microphone audio and return the whole text."""
-    # Each cleanup is registered the moment there is something to clean up, and
-    # runs in reverse order: end the stream, close the provider, close the mic.
+    provider_errors: list[BaseException] | None = None,
+) -> None:
+    """Connect, run the three tasks until one stops, then release everything."""
     async with AsyncExitStack() as resources:
+        # Registered before connect(), so a failed start still releases both.
         resources.push_async_callback(transport.disconnect)
         resources.push_async_callback(close_if_supported, stt)
         await transport.connect()
@@ -124,91 +263,20 @@
         await stt.start_stream()
         resources.push_async_callback(stt.end_stream)

-        clock = Clock(started=time.monotonic())
-        segments: list[str] = []
-        print(f"Speak for {duration_s:g} seconds...")
-
-        async def feed_audio() -> None:
-            """Send microphone chunks to STT until the time is up."""
-            async for chunk in transport.receive_audio():
-                await stt.send_audio(chunk)
-                now = time.monotonic()
-                if loudness_dbfs(chunk.data) > QUIET_DBFS:
-                    clock.last_sound = now
-                if now - clock.started >= duration_s:
-                    break
-            clock.mic_closed = time.monotonic()
-            # "No more audio is coming." The provider now finishes its last
-            # segment. OpenAI's upload API only starts working at this point.
-            await stt.end_stream()
-
-        async def consume_events() -> None:
-            """Print each partial and final as it arrives, and keep the finals."""
-            async for event in stt.events():
-                now = time.monotonic()
-                offset_ms = (now - clock.started) * 1000
-                kind = "FINAL" if event.type == STTEventType.FINAL else "part "
-                print(f"  t+{offset_ms:6.0f}ms  [{kind}] {event.text}")
-                if event.type == STTEventType.FINAL:
-                    # One final is one finished segment. Several can arrive.
-                    segments.append(event.text)
-                    clock.text_ready = now
-                journal.append(
-                    kind=JournalRecordKind.EVENT,
-                    name=f"stt.{event.type.value}",
-                    session_id=session_id,
-                    data={
-                        "stage": "stt",
-                        "event_type": event.type.value,
-                        "text": event.text,
-                        "offset_ms": offset_ms,  # since the microphone opened
-                        "t_ms": now * 1000,  # the clock later chapters use
-                    },
+        start = time.monotonic()
+        print("Naive parrot. Talk to it. Ctrl-C when you're sick of it.")
+        ev_queue: asyncio.Queue[STTQueueItem] = asyncio.Queue()
+        observed_provider_errors = provider_errors if provider_errors is not None else []
+
+        try:
+            async with asyncio.TaskGroup() as streams:
+                streams.create_task(feed_audio(stt, transport))
+                streams.create_task(
+                    listen_stt(stt, ev_queue, journal, start, observed_provider_errors)
                 )
-
-        # Both run at once: text comes back while audio is still going out.
-        # If one fails, the group stops the other before cleanup begins.
-        async with asyncio.TaskGroup() as streams:
-            streams.create_task(feed_audio())
-            streams.create_task(consume_events())
-
-        text = " ".join(segments)
-        report_wait(clock, text, len(segments), journal, session_id)
-        return text
-
-
-def report_wait(
-    clock: Clock,
-    text: str,
-    segment_count: int,
-    journal: InMemoryRingBuffer,
-    session_id: str,
-) -> None:
-    """Print and journal how long the text took, counted from the last sound."""
-    wait_ms = clock.ms_after_last_sound(clock.text_ready)
-    open_ms = clock.ms_after_last_sound(clock.mic_closed)
-    plural = "" if segment_count == 1 else "s"
-    print(f"\n{segment_count} segment{plural}: {text or '<nothing recognized>'}")
-    if wait_ms is None or open_ms is None:
-        print(f"No text, or no sound above {QUIET_DBFS:g} dBFS. Is the right microphone selected?")
-    elif wait_ms < 0:
-        print("The text was ready before the last loud sound. Something was still making noise.")
-    else:
-        print(f"Text ready {wait_ms:.0f} ms after you stopped speaking.")
-        if wait_ms > open_ms:
-            print(f"  {open_ms:.0f} ms of that passed before the script closed the microphone.")
-    journal.append(
-        kind=JournalRecordKind.EVENT,
-        name="stt.text_ready",
-        session_id=session_id,
-        data={
-            "stage": "stt",
-            "text": text,
-            "segments": segment_count,
-            "last_sound_to_text_ms": wait_ms,
-            "last_sound_to_mic_closed_ms": open_ms,
-        },
-    )
+                streams.create_task(stop_when_parrot_ends(transport, ev_queue, journal, start))
+        except* ParrotEventStreamEndedError:
+            pass  # a normal end; the TaskGroup has already stopped the microphone task


 def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
@@ -219,43 +287,40 @@
     print(f"\nWrote bundle → {path}")


-async def main(provider: str = PROVIDERS[0]) -> None:
-    config = build_stt_config(provider)
-    session_id = f"ch02-streaming-{provider}-{int(time.time())}"
+async def main() -> None:
+    oai_key = os.getenv("OPENAI_API_KEY")
+    dg_key = os.getenv("DEEPGRAM_API_KEY")
+    if not oai_key or not dg_key:
+        raise SystemExit("Set OPENAI_API_KEY (for TTS) and DEEPGRAM_API_KEY (for STT).")

     journal = InMemoryRingBuffer(capacity=10_000)
-    # Only the config differs between providers. The code that sends audio and
-    # reads events is the same for all of them.
-    stt = create_stt_provider(config)
     transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

-    journal.append(
-        kind=JournalRecordKind.EVENT,
-        name="stt.provider.selected",
-        session_id=session_id,
-        data={
-            "provider": provider,
-            "credential_env": PROVIDER_ENV_VARS[provider],
-            "event_timing": PROVIDER_TIMING[provider],
-        },
-    )
-
+    # Deepgram sends partials while you are still talking, which the timer needs.
+    # ``sample_rate=24000`` matches the microphone format above. A provider that
+    # loses its connection for good reports it on the event bus.
+    provider_errors: list[BaseException] = []
+    event_bus = EventBus()
+    event_bus.subscribe(Error, lambda event: provider_errors.append(event.exception))
+    stt = create_stt_provider(
+        STTProviderConfig(
+            provider="deepgram",
+            api_key=dg_key,
+            params={"sample_rate": 24000, "event_bus": event_bus},
+        )
+    )
+
+    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
     try:
-        await run_streaming(stt, transport, journal, session_id)
+        await run_parrot(stt, transport, journal, provider_errors)
+    except (KeyboardInterrupt, asyncio.CancelledError):
+        pass
     finally:
-        write_bundle(journal, session_id)
-
-
-def parse_args() -> argparse.Namespace:
-    parser = argparse.ArgumentParser(description=__doc__)
-    parser.add_argument(
-        "--provider",
-        choices=PROVIDERS,
-        default=PROVIDERS[0],
-        help="openai-realtime and deepgram answer while you speak; openai answers afterwards.",
-    )
-    return parser.parse_args()
+        write_bundle(journal, SESSION_ID)


 if __name__ == "__main__":
-    asyncio.run(main(parse_args().provider))
+    try:
+        asyncio.run(main())
+    except KeyboardInterrupt:
+        pass
```

</details>
<!-- END auto:diff -->
