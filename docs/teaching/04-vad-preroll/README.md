# Chapter 4 — VAD + Pre-roll

<!-- BEGIN auto:navigation -->
**Progress: 5 of 16** · [← Chapter 3 — Parrot, the Naive Way](../03-parrot-naive/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 5 — The Blocking Agent →](../05-blocking-agent/)
<!-- END auto:navigation -->

> Listen to the sound instead of the text. A small model reports when speech starts and stops, a
> short memory rescues the first syllable, and one long sentence stops being five.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 2 — Transcribe (optional, one minute)</summary>

Answer from memory, then run the check:

A caller says "Set a timer for fifty minutes", takes a breath, and adds "and call it pasta".
What is the agent asked to do if you act on every partial? On every final?

```bash
uv run python docs/teaching/02-transcribe/partial_policy_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## Watch the microphone instead

Chapter 3's timer started from text messages. It fired in the middle of a fluent sentence, because
the messages were a second apart, and the microphone would have told it at once that you were still
talking. So look there instead.

The microphone can answer one question directly: **is somebody speaking right now?** The program
that answers it is called a *voice activity detector*, or **VAD**. It turns a stream of sound into
two events, "speech started" and "speech stopped".

The bot needs the answer to a different question: **have they finished?** That was endpointing, from
chapter 3. "I'd like to book a table for..." followed by a pause is silence, and it is not the end.
A VAD hears the silence. Somebody still has to decide what it means.

Keep the two questions apart and the rest of this chapter is easy to follow. Most of it is about the
first one, which is less simple than it looks.

## Prerequisites

- [Chapter 3](../03-parrot-naive/), for endpointing and for the feeling of being interrupted.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Check them with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if they live in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.

`vad_trace.py` and `preroll_probe.py` need no microphone and no keys. `naive_threshold.py` needs
only a microphone.

## Run it

Start with the trace. It builds a few sounds in code and shows what a VAD makes of them. The rest of
the chapter walks through its output:

```bash
uv run python docs/teaching/04-vad-preroll/vad_trace.py
```

Then the parrot again, with its new ears. Wear headphones, because it still hears itself on
speakers:

```bash
uv run python docs/teaching/04-vad-preroll/main.py
uv run python docs/teaching/04-vad-preroll/main.py --no-preroll
uv run python docs/teaching/04-vad-preroll/main.py --end-silence-ms 50
```

Say "apples, bananas, pears" and "the capital of France is... uh... Paris" to each. The first
command should handle the list and may still split the France sentence. The second may lose the
beginning of what you say. The third chops the list into pieces.

## Loud is not the same as speech

The obvious detector measures loudness. Chapter 0's RMS gives one number per chunk; call it speech
when the number is above a limit. `naive_threshold.py` does exactly that. Here it is next to Silero,
the VAD that EasyCat uses by default, listening to the same six clips. Silero gives every moment a
score between 0 and 1 for "this is speech". The table shows the highest score in each clip and the
events that came out:

```text
  sound                      loudness rule           Silero: top score   events
  12 key clicks              12 starts               0.07                none
  loud fan, nobody talking   1 start, never stops    0.02                none
  talking beside that fan    1 start, never stops    1.00                start, stop
  ordinary talking           6 starts                1.00                start, stop
  quiet talking              never starts            1.00                start, stop
  a clipped "no" (200 ms)    2 starts                0.99                none
```

Loudness is wrong in both directions. A key click is as loud as a word, and a person who sits back
from the microphone is quieter than a fan. You can move the limit, and every move trades one mistake
for the other.

What sets speech apart is its shape. In a vowel your vocal cords open and close at a steady rhythm,
so the wave repeats [roughly 90 to 255 times a
second](https://en.wikipedia.org/wiki/Voice_frequency), and your mouth emphasises some pitches over
others. Several times a second that pattern breaks off for a consonant and comes back changed. A
click has no rhythm and a fan has no syllables.

Nobody writes rules for that by hand any more. Silero is a small neural network that has listened to
a great deal of speech and noise. It takes [512 samples at 16
kHz](https://raw.githubusercontent.com/snakers4/silero-vad/master/src/silero_vad/utils_vad.py),
which is 32 ms of sound, and returns a score from 0 (surely not speech) to 1 (surely speech). It
also remembers a little from one window to the next, because 32 ms alone can be hard to judge. It is
[about 2 MB and needs under a millisecond per
window](https://raw.githubusercontent.com/snakers4/silero-vad/master/README.md), according to its
authors, so it can run all the time.

One thing it cannot do is know *who* is speaking. A television or a colleague is real speech, and
Silero will correctly say so. The bot's own voice in the microphone is real speech too, which is why
you are wearing headphones.

## From a score to two events

Look at the last row of that table. Silero was 99 percent sure about the short "no", and still
nothing happened. The next part of the output shows why. A key click, then a phrase, then quiet:

```text
  seconds   0.0             0.5            1.0             1.5            2.0             2.5
  loudness        ▆       ▃▃▃▅▅▅▅▅▅▆▆▅ ▃▅▅▅▅▅▅▃▃▃▅▅▅▅▅▄▅▆▅▃▃▄▅▅▅▅▅▄
  score                   ▁▂▆█████████▆███████████████████▆▇█████████▄▁
  events                            ^start                                           ^stop
```

The click does not move the score at all. The voice does, within about three windows, and yet the
event comes much later. In between sits a timer. A score flickers: a cough may look like speech for
a moment, and speech contains tiny silences, such as the closed lips before a "p". So the VAD
announces nothing until the score has stayed on one side of 0.5 for long enough. Waiting for a
signal to settle is called *debouncing*, and there are two of these waits:

| Wait | Setting in `VADConfig` | EasyCat's default | If it is too short | If it is too long |
|---|---|---|---|---|
| before "started" | `min_speech_duration_ms` | 250 ms | a cough or a chair starts a turn | "no" and "yes" go unnoticed |
| before "stopped" | `min_silence_duration_ms` | 50 ms | one sentence becomes several | every reply is late |

The real delays are a little longer, because the VAD only gets to decide once per 32 ms window. 250
ms takes nine windows, which is 288 ms. In the trace it took 350, since the first windows of the
phrase scored low.

The short "no" had eight good windows. One more and it would have counted. That is the price of
ignoring coughs, and you can move it:

```bash
uv run python docs/teaching/04-vad-preroll/vad_trace.py sounds --start-gate-ms 200
```

The start wait has a second job later on. When the bot is talking and the user speaks up, this is
how long it takes to notice. [Chapter 9](../09-interruption/) comes back to that.

## The first syllable has already gone by

The VAD says "started" about a third of a second *after* you started. If the bot opens the line to
STT at that moment, the beginning of your word is already in the past:

```text
you say         h h e e l l l o o o o o o
VAD is sure               ^
STT hears                 l l o o o o o o      "llo"
```

The cure is to keep the past. While nobody is speaking, the program holds on to the most recent
chunks and throws away the oldest as each new one comes in. When the VAD says "started", those saved
chunks go to STT first and the live sound follows. This is called **pre-roll**.

```mermaid
flowchart LR
    Mic([microphone]) --> Q{"Has the VAD<br/>said started?"}
    Q -- "not yet" --> Ring["pre-roll<br/>keep the newest 23 chunks"]
    Q -- "yes" --> STT[STT]
    Ring -- "once, at the start,<br/>oldest first" --> STT
```

How much past do you need? At least the start wait, since that is how late the VAD is. Then one more
window for rounding, and then some margin, because a soft "h" or "s" scores low and starts the timer
late.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** Someone says "hello". The VAD wants 250 ms of speech before it is sure, and only
> then does sound go to STT. Which part of the word gets through? How much of the past must you
> keep to save all of it: 250 ms, 300 ms, or more?
>
> ```bash
> uv run python docs/teaching/04-vad-preroll/preroll_probe.py
> ```
>
> **Look for:** without pre-roll only `llloooo` is left, 300 ms still loses the start of the `h`,
> and 460 ms saves the whole word.
>
> **Then explain:** Say why the VAD was sure later than 250 ms after the word began, and what
> that means for the size of the pre-roll.
<!-- END auto:offline-checkpoint -->

The probe draws the word as a strip. One character is 20 ms, and a dot is quiet:

```text
microphone  ..............................hhhhhheeeeeeeelllllloooooooooooo
no pre-roll                                                llloooooooooooo
300 ms                                      hhhheeeeeeeelllllloooooooooooo
460 ms                              ......hhhhhheeeeeeeelllllloooooooooooo
```

And this is the part of `vad_trace.py`'s output that measures it with the real VAD, for a "hello"
that begins at 0.80 s:

```text
  pre-roll   STT hears it from   lost from the front
     0 ms    1.16 s              360 ms
   100 ms    1.06 s              260 ms
   200 ms    0.96 s              160 ms
   300 ms    0.86 s              60 ms
   400 ms    0.76 s              0 ms
   460 ms    0.70 s              0 ms
   600 ms    0.56 s              0 ms
```

300 ms sounds safe next to a 250 ms wait, and it still loses the start of the word. The script keeps
23 chunks of 20 ms, which is 460 ms. EasyCat keeps 450. Being generous costs almost nothing here:
STT gets a little extra silence and the user waits no longer. If you raise the start wait, raise the
pre-roll with it.

Losing the front of a word means STT gets less to work with. What the transcript does with that
depends on the STT provider. "Hello" may come out as "Elo" or be guessed correctly from the rest,
and "don't cancel" can lose the only word that mattered.

## A pause is not an ending

Now the other end of the turn, where the VAD's "stopped" says less than it seems to. This is one
sentence with a pause of 450 ms in it, under four settings of the stop wait:

```text
  end silence   'stopped' arrives after     turns from one sentence
  setting       the last sound              with a 450 ms pause
    50 ms        188 ms                     2
   200 ms        348 ms                     2
   500 ms        636 ms                     1
   800 ms        924 ms                     1
```

Every row arrives about 140 ms later than its setting says. The score stays high for two or three
windows after the sound has gone, and then the wait is rounded up to whole windows.

You have seen the trade itself before. It is chapter 3's sweep, with a better signal. Patience keeps
the sentence together and makes every reply late by the same amount.

The new signal does bring two real gains. It no longer fires while you are talking, whatever STT is
doing. And what it times is a real silence, where chapter 3 timed the gap between two messages. What
it cannot do is tell a thinking pause from a finished sentence, because both sound like nothing at
all. Pre-roll repairs the start of a turn and has no effect on where it ends.

This chapter's script uses one 500 ms wait for everything: when the VAD says "stopped", the turn is
over. EasyCat splits the two questions. Its VAD reports quickly, after 50 ms, and a separate timer
then decides whether that silence was the end. Splitting them pays off because there is something to
do in between: finish the transcript, look at the punctuation, ask a model whether the sentence
sounds complete. That is [chapter 8](../08-smart-turn/).

## How the code does it

One small class turns microphone chunks into turns:

| It is | and then | so it |
|---|---|---|
| waiting | a chunk arrives | puts the chunk in the pre-roll; the oldest drops out |
| waiting | the VAD says "started" | reports `speech_started`, then hands over the pre-roll, oldest first |
| in a turn | a chunk arrives | hands it over |
| in a turn | the VAD says "stopped" | reports `speech_ended` and goes back to waiting |

<!-- BEGIN auto:snippet src=main.py symbol=MiniTurnDetector -->
```python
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
```
<!-- END auto:snippet -->

`speech_ended` carries a time: when your last sound probably was. The VAD speaks up only after its
wait, so the class subtracts the wait. Chapter 5 uses it to measure how long you sat in silence.

[`parrot`](./main.py) opens an STT stream at `speech_started`, sends it every chunk, and closes it
at `speech_ended`. Closing makes STT send whatever it still owes, and the finals are joined into one
text. That repairs two of chapter 3's failures, the repetition and the lost first half.

## How EasyCat does it

`MiniTurnDetector` has two states. EasyCat's `TurnManager`, in `turn_manager.py`, has five, and each
extra one is there for something the small one cannot do:

| `TurnManager` state | Meaning | What goes wrong without it |
|---|---|---|
| `IDLE` | nobody is speaking; pre-roll fills up | |
| `USER_SPEAKING` | the VAD said "started" | |
| `USER_PAUSED` | the VAD said "stopped", and a timer is running | every short pause ends the turn |
| `PROCESSING` | the turn is over and the agent is working | the bot answers a question you have already corrected |
| `BOT_SPEAKING` | the reply is playing, and you have not heard the end of it yet | nobody notices that you are interrupting |

One thing got worse on the way here. Chapter 3 had a task of its own that read the microphone all the
time. This chapter's loop reads a chunk, waits for the turn to end and then speaks, all in one line, so
nobody listens while the bot talks. That keeps the code short, and chapter 9 puts it right. EasyCat never
stops listening:

| Toy | EasyCat | Where |
|---|---|---|
| one 500 ms wait | 50 ms in the VAD, then 500 ms, or 200 ms after a final ending in `.`, `!` or `?` | `VADConfig`, `TurnManagerConfig` |
| 460 ms of pre-roll | 450 ms (`pre_roll_ms`) | `TurnManagerConfig` |
| a new STT connection for every turn | one Deepgram connection kept open for the whole call | `stt/deepgram_provider.py` |
| the bot is deaf while it speaks | the VAD runs all the time | `session/_audio_router.py` |

You can also see a limit in that table. To leave `USER_PAUSED`, EasyCat has to be sure that you are
speaking again, and that takes the full 250 ms start wait. So although the timer is 500 ms, a pause
of more than about 300 ms already risks a split when nothing but the VAD is in charge. Chapter 8
deals with it.

## Try breaking it

- **Fool the loudness rule.** Type, tap the desk, then speak softly. Then add `--threshold 0.01` and
  try again. No setting gets all three right.

  ```bash
  uv run python docs/teaching/04-vad-preroll/naive_threshold.py
  ```

- **Cough, laugh and hum at `main.py`.** Which of them start a turn? When STT finds no words in a
  turn, the parrot stays quiet, so a false start costs little here. In chapter 9 it will interrupt
  the bot.
- **Play a podcast quietly in the room.** The VAD is right every time, and the bot is useless.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

The bot knows when you start, hears your first syllable, and waits a fair time before it answers.
All it does with that is repeat you. In [chapter 5](../05-blocking-agent/) a language model takes
the parrot's place, and a new silence appears after you stop talking, longer than the one you just
tuned.

## What changed in the code

- `create_vad()` gives you Silero, and `MiniTurnDetector` turns its events into turns.
- The timer on text messages is gone. So is the parrot's queue.
- Every turn has its own STT stream, opened at "started" and drained at "stopped".
- Finals are joined, and partials are ignored.
- The journal now has `turn.started` and `turn.ended`.
- `naive_threshold.py`, `vad_trace.py` and `preroll_probe.py` are new.

<!-- BEGIN auto:diff prev=03-parrot-naive src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>03-parrot-naive/main.py</code></summary>

```diff
--- docs/teaching/03-parrot-naive/main.py
+++ docs/teaching/04-vad-preroll/main.py
@@ -1,17 +1,19 @@
-"""Chapter 3 — Parrot, the naive way.
-
-A bot that says back whatever it thinks you just said. It decides that you have
-finished when no new text has arrived from STT for half a second. That rule is
-broken on purpose, in more ways than it looks.
-
-Run it, wear headphones, and say "The capital of France is... uh... Paris":
-
-    uv run python docs/teaching/03-parrot-naive/main.py
+"""Chapter 4 — VAD + pre-roll.
+
+The same parrot as chapter 3, but it listens to the microphone instead of
+watching for text. A voice activity detector (VAD) says when speech starts
+and stops, and a small buffer keeps the sound from just before it noticed.
+
+    uv run python docs/teaching/04-vad-preroll/main.py
+    uv run python docs/teaching/04-vad-preroll/main.py --no-preroll
+    uv run python docs/teaching/04-vad-preroll/main.py --end-silence-ms 200
+
+``vad_trace.py`` shows the same ideas without a microphone or any key.

 Dependencies:
     uv sync --extra quickstart --extra deepgram --group dev
     export OPENAI_API_KEY=...      # OpenAI TTS
-    export DEEPGRAM_API_KEY=...    # mid-speech STT partials
+    export DEEPGRAM_API_KEY=...    # Streaming STT
     uv run easycat doctor
     uv run easycat doctor --env-file .env         # if keys live in .env
     uv run easycat doctor --env-file .env --json  # for parseable checks
@@ -20,7 +22,9 @@

 from __future__ import annotations

+import argparse
 import asyncio
+import collections
 import os
 import time
 import types
@@ -28,198 +32,83 @@
 from pathlib import Path

 from easycat import LocalTransportConfig
-from easycat.audio_format import PCM16_MONO_24K
+from easycat.audio_format import PCM16_MONO_24K, AudioChunk
 from easycat.debug.export import export_debug_bundle
-from easycat.events import Error, EventBus, STTEvent, STTEventType
+from easycat.events import EventBus, STTEventType, VADStartSpeaking, VADStopSpeaking
 from easycat.recipes import speak
 from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
 from easycat.runtime.capabilities import close_if_supported
 from easycat.stt.factory import STTProviderConfig, create_stt_provider
 from easycat.transports.local import LocalTransport
-
-SILENCE_TIMEOUT_S = 0.5  # no new text for this long means "you have finished"
+from easycat.vad import VADConfig
+from easycat.vad.factory import create_vad
+
+END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
+PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
 RUNS_DIR = Path(__file__).parent / "runs"
-SESSION_ID = f"ch03-parrot-{int(time.time())}"
-STTQueueItem = tuple[int, STTEvent, float] | None
-
-
-# ── The parrot. This is the chapter. ──────────────────────────────
-
-
-async def parrot_events(
-    transport,
-    ev_queue: asyncio.Queue[STTQueueItem],
-    journal: InMemoryRingBuffer,
-    start: float,
-) -> None:
-    """Say the latest text back whenever STT has been silent for the timeout."""
-    last_text = ""
-    while True:
-        try:
-            item = await asyncio.wait_for(ev_queue.get(), timeout=SILENCE_TIMEOUT_S)
-        except TimeoutError:
-            if last_text:
-                record_fire(journal, text=last_text, offset_ms=(time.monotonic() - start) * 1000)
-                await speak_and_record(transport, journal, last_text, start)
-                last_text = ""
-            continue
-        if item is None:  # the STT stream has ended
-            break
-        event_id, event, received_offset_ms = item
-        # Acting on a partial breaks chapter 2's rule. Keeping only the newest
-        # text breaks another one. Both are on purpose.
-        last_text = event.text
-        offset_ms = (time.monotonic() - start) * 1000
-        kind = "FINAL" if event.type == STTEventType.FINAL else "part "
-        print(f"  t+{offset_ms:6.0f}ms  [{kind}] {event.text}")
-        record_stt_consumed(
-            journal,
-            event_id=event_id,
-            event=event,
-            received_offset_ms=received_offset_ms,
-            consumed_offset_ms=offset_ms,
-            queue_depth=ev_queue.qsize(),
-        )
-
-
-async def speak_and_record(
-    transport, journal: InMemoryRingBuffer, text: str, start: float
-) -> None:
-    """Turn text into sound, queue it for the speaker, and note what was queued."""
-    accepted_chunks, rejected_chunks = await speak(transport, text)
-    record_delivery(
-        journal,
-        text=text,
-        accepted_chunks=accepted_chunks,
-        rejected_chunks=rejected_chunks,
-        offset_ms=(time.monotonic() - start) * 1000,
-    )
-
-
-async def feed_audio(stt, transport) -> None:
-    """Microphone to STT, all the time, even while the parrot is talking."""
-    async for chunk in transport.receive_audio():
-        await stt.send_audio(chunk)
-
-
-async def listen_stt(
-    stt,
-    ev_queue: asyncio.Queue[STTQueueItem],
-    journal: InMemoryRingBuffer,
-    start: float,
-    provider_errors: list[BaseException] | None = None,
-) -> None:
-    """Move STT events to the parrot's queue, noting when each one arrived."""
-    event_id = 0
-    async for event in stt.events():
-        event_id += 1
-        received_offset_ms = (time.monotonic() - start) * 1000
-        record_stt_received(
-            journal,
-            event_id=event_id,
-            event=event,
-            offset_ms=received_offset_ms,
-            queue_depth=ev_queue.qsize(),
-        )
-        await ev_queue.put((event_id, event, received_offset_ms))
-    # A lost connection also ends this stream, and its Error event is delivered by
-    # a task that has not run yet. Let it run, so a failure is not mistaken for a
-    # normal end.
-    await asyncio.sleep(0)
-    if provider_errors:
-        raise provider_errors[-1]
-    await ev_queue.put(None)
-
-
-# ── Journal records, read back by inspect_timeout.py ──────────────
-
-
-def record_stt_received(
-    journal: InMemoryRingBuffer,
-    *,
-    event_id: int,
-    event: STTEvent,
-    offset_ms: float,
-    queue_depth: int,
-) -> None:
-    """Record when an STT event reached this process."""
-    journal.append(
-        kind=JournalRecordKind.EVENT,
-        name="stt.received",
-        session_id=SESSION_ID,
-        data={
-            "stage": "stt",
-            "event_id": event_id,
-            "event_type": event.type.value,
-            "text": event.text,
-            "offset_ms": offset_ms,
-            "queue_depth_before_put": queue_depth,
-        },
-    )
-
-
-def record_stt_consumed(
-    journal: InMemoryRingBuffer,
-    *,
-    event_id: int,
-    event: STTEvent,
-    received_offset_ms: float,
-    consumed_offset_ms: float,
-    queue_depth: int,
-) -> None:
-    """Record when the parrot got round to reading it (late, if it was speaking)."""
-    journal.append(
-        kind=JournalRecordKind.EVENT,
-        name=f"stt.{event.type.value}",
-        session_id=SESSION_ID,
-        data={
-            "stage": "stt",
-            "event_id": event_id,
-            "event_type": event.type.value,
-            "text": event.text,
-            "offset_ms": consumed_offset_ms,
-            "received_offset_ms": received_offset_ms,
-            "consumer_lag_ms": consumed_offset_ms - received_offset_ms,
-            "queue_depth_after_get": queue_depth,
-        },
-    )
-
-
-def record_fire(journal: InMemoryRingBuffer, *, text: str, offset_ms: float) -> None:
-    """Record the moment the parrot decided that you had finished."""
-    print(f"  t+{offset_ms:6.0f}ms  PARROT → {text!r}")
-    journal.append(
-        kind=JournalRecordKind.EVENT,
-        name="parrot.fire",
-        session_id=SESSION_ID,
-        data={
-            "stage": "parrot",
-            "committed_text": text,
-            "silence_timeout_s": SILENCE_TIMEOUT_S,
-            "offset_ms": offset_ms,
-        },
-    )
+
+
+class MiniTurnDetector:
+    """Turn a stream of microphone chunks into turns.
+
+    Yields one tagged event at a time:
+
+        ("speech_started", None)   once per turn, when the VAD is sure
+        ("frame",          chunk)  the pre-roll first, then live audio
+        ("speech_ended",   time)   once per turn; ``time`` is our estimate of
+                                   when the user's last sound happened
+    """
+
+    def __init__(
+        self,
+        vad,
+        preroll_frames: int = PREROLL_FRAMES,
+        silence_wait_ms: int = END_SILENCE_MS,
+    ) -> None:
+        self._vad = vad
+        self._preroll: collections.deque[AudioChunk] = collections.deque(maxlen=preroll_frames)
+        self._silence_wait_ms = silence_wait_ms
+        self._speaking = False
+
+    async def frames(self, audio_iter):
+        async for chunk in audio_iter:
+            vad_events = [ev async for ev in self._vad.process(chunk)]
+            for ev in vad_events:
+                if isinstance(ev, VADStartSpeaking):
+                    self._speaking = True
+                    yield "speech_started", None
+                    while self._preroll:
+                        yield "frame", self._preroll.popleft()
+                elif isinstance(ev, VADStopSpeaking):
+                    self._speaking = False
+                    # VAD speaks up only after the wait, so the user's last
+                    # sound was that long ago.
+                    yield "speech_ended", time.monotonic() - self._silence_wait_ms / 1000
+            if self._speaking:
+                yield "frame", chunk
+            else:
+                self._preroll.append(chunk)


 def record_delivery(
     journal: InMemoryRingBuffer,
     *,
+    session_id: str,
     text: str,
     accepted_chunks: int,
     rejected_chunks: int,
-    offset_ms: float,
 ) -> None:
     """Record how much of the reply the transport took. Chapter 9 uses this."""
     journal.append(
         kind=JournalRecordKind.EVENT,
         name="parrot.delivery",
-        session_id=SESSION_ID,
+        session_id=session_id,
         data={
             "stage": "parrot",
             "committed_text": text,
             "accepted_chunks": accepted_chunks,
             "rejected_chunks": rejected_chunks,
-            "offset_ms": offset_ms,
+            "t_ms": time.monotonic() * 1000,
         },
     )
     if rejected_chunks:
@@ -229,54 +118,78 @@
         )


-# ── Starting and stopping cleanly. Skip this on a first read. ─────
-
-
-class ParrotEventStreamEndedError(RuntimeError):
-    """Tells the TaskGroup that the STT stream ended, so the microphone task can stop."""
-
-
-async def stop_when_parrot_ends(
+async def parrot(
     transport,
-    ev_queue: asyncio.Queue[STTQueueItem],
+    stt_factory,
+    detector: MiniTurnDetector,
     journal: InMemoryRingBuffer,
-    start: float,
+    session_id: str,
 ) -> None:
-    """When the STT stream ends, stop the microphone task too."""
-    await parrot_events(transport, ev_queue, journal, start)
-    raise ParrotEventStreamEndedError
-
-
-async def run_parrot(
-    stt,
-    transport,
-    journal: InMemoryRingBuffer,
-    provider_errors: list[BaseException] | None = None,
-) -> None:
-    """Connect, run the three tasks until one stops, then release everything."""
-    async with AsyncExitStack() as resources:
-        # Registered before connect(), so a failed start still releases both.
-        resources.push_async_callback(transport.disconnect)
-        resources.push_async_callback(close_if_supported, stt)
-        await transport.connect()
-
-        await stt.start_stream()
-        resources.push_async_callback(stt.end_stream)
-
-        start = time.monotonic()
-        print("Naive parrot. Talk to it. Ctrl-C when you're sick of it.")
-        ev_queue: asyncio.Queue[STTQueueItem] = asyncio.Queue()
-        observed_provider_errors = provider_errors if provider_errors is not None else []
-
-        try:
-            async with asyncio.TaskGroup() as streams:
-                streams.create_task(feed_audio(stt, transport))
-                streams.create_task(
-                    listen_stt(stt, ev_queue, journal, start, observed_provider_errors)
+    """For each turn: stream its audio to STT, join the finals, say them back."""
+    stt = None
+    collected_final = ""
+
+    try:
+        async for tag, chunk in detector.frames(transport.receive_audio()):
+            if tag == "speech_started":
+                if stt is None:
+                    stt = stt_factory()
+                    await stt.start_stream()
+                    collected_final = ""
+                    journal.append(
+                        kind=JournalRecordKind.EVENT,
+                        name="turn.started",
+                        session_id=session_id,
+                        data={"stage": "turn", "t_ms": time.monotonic() * 1000},
+                    )
+
+            elif tag == "frame" and stt is not None:
+                await stt.send_audio(chunk)
+
+            elif tag == "speech_ended" and stt is not None:
+                # Ending the stream makes STT send whatever it still owes us.
+                # One turn can yield several FINAL segments, each with only its
+                # own words, so join them. If the VAD was fooled by a noise, no
+                # FINAL arrives and the parrot stays quiet.
+                active_stt = stt
+                finals: list[str] = []
+                try:
+                    await active_stt.end_stream()
+                    async for event in active_stt.events():
+                        if event.type == STTEventType.FINAL and event.text.strip():
+                            finals.append(" ".join(event.text.split()))
+                    collected_final = " ".join(finals)
+                finally:
+                    stt = None
+                    await close_if_supported(active_stt)
+
+                journal.append(
+                    kind=JournalRecordKind.EVENT,
+                    name="turn.ended",
+                    session_id=session_id,
+                    data={
+                        "stage": "turn",
+                        "t_ms": time.monotonic() * 1000,
+                        "text": collected_final,
+                    },
                 )
-                streams.create_task(stop_when_parrot_ends(transport, ev_queue, journal, start))
-        except* ParrotEventStreamEndedError:
-            pass  # a normal end; the TaskGroup has already stopped the microphone task
+
+                if collected_final.strip():
+                    print(f"  → parrot: {collected_final!r}")
+                    accepted_chunks, rejected_chunks = await speak(transport, collected_final)
+                    record_delivery(
+                        journal,
+                        session_id=session_id,
+                        text=collected_final,
+                        accepted_chunks=accepted_chunks,
+                        rejected_chunks=rejected_chunks,
+                    )
+    finally:
+        if stt is not None:
+            try:
+                await stt.end_stream()
+            finally:
+                await close_if_supported(stt)


 def write_bundle(journal: InMemoryRingBuffer, session_id: str) -> None:
@@ -288,35 +201,60 @@


 async def main() -> None:
+    parser = argparse.ArgumentParser(description="A parrot that waits for you to stop talking.")
+    parser.add_argument(
+        "--no-preroll",
+        action="store_true",
+        help="Throw away the sound from before the VAD noticed you.",
+    )
+    parser.add_argument(
+        "--end-silence-ms",
+        type=int,
+        default=END_SILENCE_MS,
+        help="Quiet needed before a turn is over (default: %(default)s).",
+    )
+    args = parser.parse_args()
+
     oai_key = os.getenv("OPENAI_API_KEY")
     dg_key = os.getenv("DEEPGRAM_API_KEY")
     if not oai_key or not dg_key:
-        raise SystemExit("Set OPENAI_API_KEY (for TTS) and DEEPGRAM_API_KEY (for STT).")
+        raise SystemExit("Set OPENAI_API_KEY (TTS) and DEEPGRAM_API_KEY (STT).")
+
+    preroll = 0 if args.no_preroll else PREROLL_FRAMES
+    session_id = f"ch04-vad-{'nopreroll' if args.no_preroll else 'preroll'}-{int(time.time())}"
+    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
+    print(f"Pre-roll: {preroll * 20} ms. End silence: {args.end_silence_ms} ms.")

     journal = InMemoryRingBuffer(capacity=10_000)
     transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

-    # Deepgram sends partials while you are still talking, which the timer needs.
-    # ``sample_rate=24000`` matches the microphone format above. A provider that
-    # loses its connection for good reports it on the event bus.
-    provider_errors: list[BaseException] = []
-    event_bus = EventBus()
-    event_bus.subscribe(Error, lambda event: provider_errors.append(event.exception))
-    stt = create_stt_provider(
-        STTProviderConfig(
-            provider="deepgram",
-            api_key=dg_key,
-            params={"sample_rate": 24000, "event_bus": event_bus},
+    def stt_factory():
+        return create_stt_provider(
+            STTProviderConfig(
+                provider="deepgram",
+                api_key=dg_key,
+                params={"sample_rate": 24000, "event_bus": EventBus()},
+            )
         )
-    )
-
-    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
+
     try:
-        await run_parrot(stt, transport, journal, provider_errors)
-    except (KeyboardInterrupt, asyncio.CancelledError):
-        pass
+        async with AsyncExitStack() as resources:
+            resources.push_async_callback(transport.disconnect)
+            await transport.connect()
+
+            vad = create_vad(VADConfig(min_silence_duration_ms=args.end_silence_ms))
+            resources.push_async_callback(close_if_supported, vad)
+            detector = MiniTurnDetector(
+                vad, preroll_frames=preroll, silence_wait_ms=args.end_silence_ms
+            )
+
+            print("Speak. The parrot answers when you stop. Ctrl-C to quit.")
+            try:
+                await parrot(transport, stt_factory, detector, journal, session_id)
+            except (KeyboardInterrupt, asyncio.CancelledError):
+                pass
     finally:
-        write_bundle(journal, SESSION_ID)
+        write_bundle(journal, session_id)


 if __name__ == "__main__":
```

</details>
<!-- END auto:diff -->
