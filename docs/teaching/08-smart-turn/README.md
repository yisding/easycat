# Chapter 8 — Smart-turn

<!-- BEGIN auto:navigation -->
**Progress: 9 of 16** · [← Chapter 7 — Tools, Mid-stream](../07-tools/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 9 — Interruption / Barge-in →](../09-interruption/)
<!-- END auto:navigation -->

> Teach the bot to tell a pause for thought from the end of a sentence, so that it can answer sooner
> and still let you think.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 6 — Streaming Agent + Sentence TTS (optional, one minute)</summary>

Answer from memory, then run the check:

Four replies are spoken whole and then sentence by sentence: one short sentence, five
sentences, `Sure!` plus a long sentence, and one long sentence. Which of them start sooner by
sentence, and which one has a hole in the middle?

```bash
uv run python docs/teaching/06-streaming-agent/overlap_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## Two pauses that sound the same

Somebody reads out a phone number: "My number is oh seven nine... four four two." Somebody else asks
"What time do you open?" and stops. In both cases the voice detector hears speech, and then it hears
quiet. For the first person the quiet is a breath. For the second it is the end.

Since chapter 4 the bot has had one rule for both: after 500 ms of quiet, the turn is over. Deciding
that a turn is over is called **endpointing**, and there are two ways to get it wrong:

- **Cutting in.** The user was only pausing, and the bot starts to answer half a sentence.
- **Keeping them waiting.** The user has finished, and the bot sits there making sure.

With a silence rule you have a single knob, and it makes one mistake rarer by making the other one
worse. Here are twelve short utterances, six with a pause in the middle and six that are finished.
They are invented, with pauses of 340 to 1,100 ms:

| End the turn after | Cut off mid-sentence | Wait after a finished sentence |
|---|---|---|
| 200 ms of quiet | 6 of 6 | 200 ms |
| 500 ms of quiet | 4 of 6 | 500 ms |
| 800 ms of quiet | 1 of 6 | 800 ms |

There is no good row in this table. The last one is polite, and every answer comes almost a second
late, even to "yes".

## A second opinion

You don't have this trouble when you talk to people, because you listen to more than silence. "My
number is oh seven nine" does not sound finished, and you would never jump in there. "I'd like a
pizza" could go either way on paper. Said aloud, you can often hear whether "with mushrooms" is
coming.

A small model can learn the same thing from many recordings of finished and unfinished turns. The
one that comes with EasyCat is called **smart-turn**. Its first part is borrowed from Whisper Tiny, a
small speech recogniser, and knows what speech sounds like. A small second part turns that into a
verdict. The whole thing is an 8 MB file that runs on your own CPU, so nothing is sent anywhere. You
give it the sound of the turn so far, up to the last 8 seconds, and it returns one number between 0
and 1: how likely it is that the speaker is done. For example:

```text
"What time do you open?"          0.97    very likely done
"I would like to book"            0.08    there is more to come
```

It gets the sound and not a transcript, so it has both your words and the way you said them. Nobody
wrote rules into it, such as "a falling voice means done". That rule would be wrong anyway: questions
often end on a rise, and they are finished.

Two limits matter for how you use it:

- **It is wrong sometimes.** On the makers' own test recordings, version 3.2 judges [94% of the
  English ones correctly](https://huggingface.co/pipecat-ai/smart-turn-v3/raw/main/benchmarks/smart-turn-v3.2-cpu.md).
  That is a mistake about once in every 17 pauses, so there has to be a plan for when it is wrong.
- **It always answers.** Give it the hum of a fan, and you still get a number. So it cannot replace
  the voice detector. The detector says when there was speech and then a pause, and only then is the
  model asked.

## The new rule

Ask early, and keep the old silence rule as a safety net:

```text
200 ms of quiet          ask the model
   "done"                the turn is over
   "not done"            keep listening
      you go on          same turn, nothing happened
      800 ms more quiet  the turn is over anyway
```

A finished sentence now costs 200 ms of quiet plus about 40 ms for the model. A pause that the model
recognises may last much longer than before. And when the model wrongly believes that you will go on,
you get your answer late, but you get it:

```text
"What time do you open?"
   quiet  |- 200 -|40|  answer                                    240 ms

"I think so"        the model wrongly says "not done"
   quiet  |- 200 -|40|------------- 800 -------------|  answer  1,040 ms
```

Here are the same twelve utterances with the new rule added:

```text
                                        silence 200  silence 500  silence 800   smart-turn
Paused, then went on
  My number is oh seven nine    340 ms      CUT OFF           ok           ok           ok
  Can you tell me whether       440 ms      CUT OFF           ok           ok           ok
  It is at twelve High Street   540 ms      CUT OFF      CUT OFF           ok      CUT OFF
  I would like to book          600 ms      CUT OFF      CUT OFF           ok           ok
  I need milk, eggs             700 ms      CUT OFF      CUT OFF           ok           ok
  So what I was thinking was   1100 ms      CUT OFF      CUT OFF      CUT OFF      CUT OFF
Finished
  What time do you open?                     200 ms       500 ms       800 ms       240 ms
  Book it for Friday, please.                200 ms       500 ms       800 ms       240 ms
  That is everything, thanks.                200 ms       500 ms       800 ms       240 ms
  No, the other one.                         200 ms       500 ms       800 ms       240 ms
  Yes.                                       200 ms       500 ms       800 ms       240 ms
  I think so                                 200 ms       500 ms       800 ms      1040 ms
People cut off mid-sentence                       6            4            1            2
Average wait after the end, ms                  200          500          800          373
```

Look at the last two rows. Smart-turn beats the 500 ms rule in both. Against the 800 ms rule it is
twice as fast, and it cuts off one person more. The two people it cuts off show its two
weak spots. "It is at twelve High Street" sounds finished, and the town was still to come. "So what
I was thinking was..." is recognised as unfinished, but the pause is longer than the safety net
allows.

The probabilities behind this table are invented, like the utterances and the two examples above. So
it shows how the rule works, and says nothing about how good the model is.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** Twelve pauses are judged by silence alone (200, 500 and 800 ms) and by smart-turn.
> Which silence length avoids both cutting people off and making them wait? How long does
> smart-turn take when it says done, and when it says not done?
>
> ```bash
> uv run python docs/teaching/08-smart-turn/endpoint_wait_probe.py
> ```
>
> **Look for:** no silence length avoids both mistakes; smart-turn takes 240 ms after `done` and
> 1,040 ms after `not done`.
>
> **Then explain:** Smart-turn's slow case is slower than plain 800 ms silence. Say why it is
> still quicker on average, and when it would not be.
<!-- END auto:offline-checkpoint -->

## Prerequisites

- [Chapter 6](../06-streaming-agent/), because this bot is that one with a new detector. It has no
  tools, so that every wait you hear is the detector's.
- `uv sync --extra quickstart --extra deepgram --group dev`. The model is included.
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`, for `main.py` only. Check them with
  `uv run easycat doctor`, or `uv run easycat doctor --env-file .env` if they live in `.env`; in
  that case also add `--env-file .env` after `uv run` in the commands below. A script can
  read the result of `uv run easycat doctor --env-file .env --json`.
- Live runs may incur charges and send your audio and transcripts to those providers:
  review your billing and usage limits and their provider data-handling policies, and use
  non-sensitive test content.

## Run it

Start with the detector alone. This needs a microphone and no keys, and your voice stays on your
computer:

```bash
uv run python docs/teaching/08-smart-turn/listen.py
```

Say "I'd like to book... a table for two", with a pause that you make longer each time. You will see
something like this:

```text
you are talking
  smart-turn: 0.03 → not done, keep listening (28 ms)
  smart-turn: 0.97 → done (31 ms)
  turn over, 231 ms after your last sound
```

The script cannot know when your last sound was. It subtracts its 200 ms setting from the moment the
detector reported the pause. [Chapter 4](../04-vad-preroll/) showed that this report comes about 140
ms later than the setting says, so the real wait is nearer to 370 ms. The same 140 ms are missing from
every wait on this page, so you can still compare them with each other.

Play with it for a few minutes. Try a phone number, a list, a question, "um", and a single "yes".
You will soon find something that it gets wrong.

Then hear what it does to a conversation. Put on headphones, and run the bot first with the patient
800 ms rule and then with the model:

```bash
uv run python docs/teaching/08-smart-turn/main.py --backend vad
uv run python docs/teaching/08-smart-turn/main.py --backend smart
```

The table above comes from a program that needs neither a microphone nor the model:

```bash
uv run python docs/teaching/08-smart-turn/endpoint_wait_probe.py --table
```

## Is it really faster?

It depends on what you compare it with, and on how you talk. When the model says "done", you wait 240
ms instead of 800. When it misses the end, you wait 1,040, which is worse than the plain rule. So
smart-turn has to recognise enough of your endings to pay for the ones it misses. With these numbers
that point is at 30%:

```text
recognises 30% of the endings    0.3 x 240  +  0.7 x 1040  =  800 ms   no gain
recognises 90% of the endings    0.9 x 240  +  0.1 x 1040  =  320 ms
```

For a normal conversation that is an easy win. It could be a loss for a caller whose way of speaking
the model has hardly ever heard, or on a line so bad that it can't tell.

Be careful where you look for the gain. The **turn gap** that the script prints starts at the final
transcript, and that comes after everything in this chapter. It should be about the same for both
backends. The difference is in the **voice-to-voice gap**, which starts at your last sound. If you
measured this chapter with the turn gap, you would conclude that it does nothing.

## How the code does it

The detector from chapter 4 was either idle or speaking. Now it has a third state,
<!-- auto:linkhash src=main.py symbol=MiniTurnDetector -->[`pending`](./main.py#L68-L182), for "there is a
pause and I am not convinced". This is the heart of it, shortened:

```python
if isinstance(ev, VADStartSpeaking):
    if state == "idle":
        yield "speech_started", None  # a new turn
    state = "speaking"  # from "pending": the same turn goes on
elif isinstance(ev, VADStopSpeaking):
    if await classify():
        yield "speech_ended", end_turn("smart_turn")
    else:
        state, pending_since = "pending", now()

if state == "pending" and now() - pending_since >= 0.8:
    yield "speech_ended", end_turn("fallback")
```

Three details are easy to miss.

**The model hears the whole turn.** If you pause twice, the second question to the model covers
everything since you began, not only the words after the first pause. "A table for two" alone sounds
different from the end of "I'd like to book a table for two".

**It keeps sending sound to STT while it is pending.** If you go on, nothing is missing from the
transcript. If the detector ended the speech recognition at each pause, you would get two halves.

**It loads before the microphone opens.** The first call to a model like this includes loading it,
which took over 200 ms on the machine this was written on. The calls after that took 25 to 60 ms, and
more when the machine was busy. `load_smart_turn` runs the model once on silence, so that your first
sentence isn't the slow one.

## When it is wrong

**It says "done" and you were not.** The bot starts to answer half a sentence. This chapter's bot
cannot recover. While it answers, nobody reads the microphone, so the rest of your sentence waits in
the queue and becomes the next question. The model is sent only that second half, because this bot
has no memory. A bot that keeps listening could drop the reply and start again, and
[chapter 9](../09-interruption/) builds what that takes.

**It says "not done" and you were.** You wait a second. This is the milder mistake, and it is why the
safety net exists.

**You think for longer than the safety net allows.** With 200 + 40 + 800 ms you might expect to have
1,040 ms. In practice it is about 790. The voice detector needs 250 ms of speech to be sure that you
are talking again, and the clock keeps running until it is.

You can trade the first two against each other by moving the **threshold**, which is 0.5 here. A
higher one makes the bot more patient and slower. It is the old knob again, with better information
behind it. Exercise 1 lets you turn it.

## What else can tell you

Sound is one source of information. There are others, and they fail in different ways:

| Signal | What it adds | Where it fails |
|---|---|---|
| silence | always available, needs nothing | cannot tell a breath from an ending |
| the sound of the turn | how finished it sounds | "It is at twelve High Street" |
| the transcript | a final that ends in a full stop is probably a sentence | STT puts full stops after half sentences too, and it arrives a little late |
| the STT service | some services, such as [Deepgram Flux](https://developers.deepgram.com/docs/flux/quickstart), detect the end of the turn while they transcribe | you get their judgement, and it works only with them |
| your own question | after "What's your card number?" long pauses are normal | you have to write it yourself |

The last one costs almost nothing and is often forgotten. A bot that has just asked for a sixteen
digit number should simply wait longer.

## How EasyCat does it

| This chapter | EasyCat | What that prevents |
|---|---|---|
| asks after 200 ms of quiet, about 350 in practice | asks as soon as the voice detector reports a pause: 50 ms by setting, about 190 in practice ([chapter 4](../04-vad-preroll/) measured both) | about 150 ms of waiting on every turn |
| "not done" allows 800 ms more | allows `end_of_turn_silence_ms` more, 500 by default (`TurnManager` in `turn_manager.py`) | a turn that never ends |
| stops with an error if the model fails | an error, or no answer within 2 seconds, counts as "not done" | a call that dies because of a helper |
| always on | on by default for the local microphone, and off if the STT service finds the end of the turn itself. Otherwise you choose, with `EasyConfig(smart_turn=True)` | two judges that disagree |
| loaded before the microphone opens | warmed up while the session starts | a slow first turn |
| after a wrong "done", answers half a sentence | when you go on speaking, cancels the reply that was on its way and starts a new turn | an answer to a question you had not finished |

Without smart-turn, EasyCat uses the silence rule, and there is one surprise in it. The wait is 500
ms, yet the longest pause you can make within one turn is only about 300. The reason is the one
above: 250 ms of new speech are needed before the bot believes that you have gone on. When the
transcript ends in a full stop, the wait is only 200 ms, and then even a short pause can split a
turn.

If your callers need time to think, turn on smart-turn and then raise `end_of_turn_silence_ms`, for
example to 1,500. Without smart-turn, that would add a second to every turn whose transcript does not
end in a full stop. With it, only the endings that the model misses get slower, and an unfinished
sentence gets more than a second to continue. The
[feature guide](../../using-easycat/03-conversation-controls/) shows the settings.

One warning for later, when you measure a bot ([chapter 12](../12-evals-and-latency/)): EasyCat's total
latency per turn starts when the turn has been declared over. Nothing you gain or lose in this chapter
shows up in it. The wait has a number of its own there.

## Try breaking it

- **Read out a phone number in groups.** Do it with both backends.
- **Say "I was thinking..." and stop for good.** This time the model is right that you are not done,
  and you are done anyway. Count how long you wait.
- **Say only "yes" ten times.** One short word gives the model very little to go on.
- **Set `SMART_FALLBACK_MS = 3000`.** Speak normally for a minute, and notice which of your
  sentences now feel slow.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

In the last three chapters the bot learned to start sooner, to cover its lookups, and to wait while
you think. What it cannot do is stop. Say "no, wait" in the middle of an answer, and it talks on to
the end. [Chapter 9](../09-interruption/) makes it listen while it speaks.

## What changed in the code

This chapter starts from chapter 6, so the tools from chapter 7 are gone again.

- `MiniTurnDetector` has the third state, and it keeps the sound of the turn for the model.
- `load_smart_turn` creates the model and warms it up.
- `--backend` chooses between 800 ms of silence and the model.
- The journal gets two new records: `smart_turn.classify` for every verdict, and
  `turn.endpoint_commit` with the parts of every wait.

<!-- BEGIN auto:diff prev=06-streaming-agent src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>06-streaming-agent/main.py</code></summary>

```diff
--- docs/teaching/06-streaming-agent/main.py
+++ docs/teaching/08-smart-turn/main.py
@@ -1,16 +1,16 @@
-"""Chapter 6 — Streaming agent + sentence-boundary TTS.
-
-Chapter 5 waited for the whole reply before it spoke. This version reads the
-reply as the model writes it and hands each sentence to the voice as soon as it is
-complete, so a long answer starts playing while the model is still writing it.
-
-    uv run python docs/teaching/06-streaming-agent/main.py
-
-``overlap_probe.py --draw`` shows the overlap without a key or microphone, and
-``measure_start.py`` measures it in the bundle this script saves.
+"""Chapter 8 — Smart-turn.
+
+Chapter 6's bot with a second opinion on silence. After a short pause it asks a small
+model whether the user sounds finished, and answers at once if the model says yes.
+
+    uv run python docs/teaching/08-smart-turn/main.py --backend vad    # silence only
+    uv run python docs/teaching/08-smart-turn/main.py --backend smart  # ask the model
+
+``listen.py`` shows the model's verdicts with only a microphone, and
+``endpoint_wait_probe.py --table`` compares the two rules without one.

 Dependencies:
-    uv sync --extra quickstart --extra deepgram --group dev
+    uv sync --extra quickstart --extra deepgram --group dev     # includes smart-turn
     export OPENAI_API_KEY=...
     export DEEPGRAM_API_KEY=...
     uv run easycat doctor
@@ -21,6 +21,7 @@

 from __future__ import annotations

+import argparse
 import asyncio
 import collections
 import os
@@ -31,7 +32,7 @@

 from openai import AsyncOpenAI

-from easycat import LocalTransportConfig
+from easycat import LocalTransportConfig, SmartTurnConfig
 from easycat.audio_format import PCM16_MONO_24K, AudioChunk
 from easycat.debug.export import export_debug_bundle
 from easycat.events import (
@@ -44,6 +45,7 @@
 from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
 from easycat.runtime.capabilities import close_if_supported
 from easycat.session import split_at_sentence_boundaries
+from easycat.smart_turn import create_smart_turn
 from easycat.strip_markdown import strip_markdown
 from easycat.stt.factory import create_stt
 from easycat.transports.local import LocalTransport
@@ -52,45 +54,132 @@
 from easycat.vad import VADConfig
 from easycat.vad.factory import create_vad

-END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
 PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
 MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"
-SESSION_ID = f"ch06-streaming-{int(time.time())}"
+SESSION_ID = f"ch08-smart-turn-{int(time.time())}"
+
+VAD_BASELINE_SILENCE_MS = 800  # --backend vad: this much quiet ends the turn
+SMART_EARLY_SILENCE_MS = 200  # --backend smart: ask the model after this much
+SMART_FALLBACK_MS = 800  # model said "not done": wait this much longer, then give up
+SMART_THRESHOLD = 0.5  # "done" means a probability above this


 class MiniTurnDetector:
-    """Same as chapter 4."""
+    """Chapter 4's detector with a third state between speaking and done.
+
+    Without ``smart_turn``, a pause of ``silence_wait_ms`` ends the turn. With it, the
+    pause only asks the question. "Done" ends the turn now. "Not done" makes the turn
+    ``pending``: more speech carries on with the same turn, and ``fallback_ms`` of
+    further quiet ends it anyway.
+    """

     def __init__(
         self,
         vad,
         preroll_frames: int = PREROLL_FRAMES,
-        silence_wait_ms: int = END_SILENCE_MS,
+        silence_wait_ms: int = VAD_BASELINE_SILENCE_MS,
+        *,
+        smart_turn=None,
+        threshold: float = SMART_THRESHOLD,
+        fallback_ms: int = SMART_FALLBACK_MS,
+        journal: InMemoryRingBuffer | None = None,
     ) -> None:
         self._vad = vad
         self._preroll: collections.deque[AudioChunk] = collections.deque(maxlen=preroll_frames)
         self._silence_wait_ms = silence_wait_ms
-        self._speaking = False
+        self._smart = smart_turn
+        self._threshold = threshold
+        self._fallback_ms = fallback_ms
+        self._journal = journal
+        self._state = "idle"  # idle | speaking | pending
+        self._turn_audio: list[AudioChunk] = []  # what the model gets to hear
+        self._speech_end_t = 0.0  # estimate of the user's last sound
+        self._pending_since = 0.0
+        self._inference_ms: float | None = None

     async def frames(self, audio_iter):
         async for chunk in audio_iter:
             vad_events = [ev async for ev in self._vad.process(chunk)]
             for ev in vad_events:
                 if isinstance(ev, VADStartSpeaking):
-                    self._speaking = True
-                    yield "speech_started", None
-                    while self._preroll:
-                        yield "frame", self._preroll.popleft()
-                elif isinstance(ev, VADStopSpeaking):
-                    self._speaking = False
+                    if self._state == "idle":
+                        yield "speech_started", None
+                        while self._preroll:
+                            self._turn_audio.append(self._preroll.popleft())
+                            yield "frame", self._turn_audio[-1]
+                    # From "pending", the user was only thinking: same turn, carry on.
+                    self._state = "speaking"
+                elif isinstance(ev, VADStopSpeaking) and self._state == "speaking":
                     # VAD speaks up only after the wait, so the user's last
                     # sound was that long ago.
-                    yield "speech_ended", time.monotonic() - self._silence_wait_ms / 1000
-            if self._speaking:
+                    self._speech_end_t = time.monotonic() - self._silence_wait_ms / 1000
+                    if await self._classify():
+                        yield "speech_ended", self._end_turn("smart_turn")
+                    else:
+                        self._state = "pending"
+                        self._pending_since = time.monotonic()
+
+            if self._state == "pending" and self._pending_ms() >= self._fallback_ms:
+                yield "speech_ended", self._end_turn("fallback")
+
+            if self._state == "idle":
+                self._preroll.append(chunk)
+            else:
+                self._turn_audio.append(chunk)
                 yield "frame", chunk
-            else:
-                self._preroll.append(chunk)
+
+    async def _classify(self) -> bool:
+        """Ask the model about the whole turn so far. True means the turn is over."""
+        if self._smart is None:
+            return True  # no second opinion: the silence was the decision
+        asked_t = time.monotonic()
+        result = await self._smart.detect(self._turn_audio)
+        self._inference_ms = (time.monotonic() - asked_t) * 1000
+        confirmed = result.probability > self._threshold
+        verdict = "done" if confirmed else "not done, keep listening"
+        print(f"  smart-turn: {result.probability:.2f} → {verdict} ({self._inference_ms:.0f} ms)")
+        if self._journal is not None:
+            self._journal.append(
+                kind=JournalRecordKind.EVENT,
+                name="smart_turn.classify",
+                session_id=SESSION_ID,
+                data={
+                    "stage": "turn",
+                    "probability": result.probability,
+                    "prediction": result.prediction,
+                    "confirmed": confirmed,
+                    "inference_ms": self._inference_ms,
+                },
+            )
+        return confirmed
+
+    def _pending_ms(self) -> float:
+        return (time.monotonic() - self._pending_since) * 1000
+
+    def _end_turn(self, reason: str) -> float:
+        """Record how the wait added up, reset, and return when the user stopped."""
+        now = time.monotonic()
+        if self._journal is not None:
+            self._journal.append(
+                kind=JournalRecordKind.EVENT,
+                name="turn.endpoint_commit",
+                session_id=SESSION_ID,
+                data={
+                    "stage": "turn",
+                    "mode": "vad" if self._smart is None else "smart",
+                    "reason": "vad_timeout" if self._smart is None else reason,
+                    "silence_wait_ms": self._silence_wait_ms,
+                    "classification_inference_ms": self._inference_ms,
+                    "pending_wait_ms": self._pending_ms() if self._state == "pending" else 0.0,
+                    "estimated_speech_end_ms": self._speech_end_t * 1000,
+                    "committed_at_ms": now * 1000,
+                    "endpoint_wait_ms": (now - self._speech_end_t) * 1000,
+                },
+            )
+        self._state = "idle"
+        self._turn_audio = []
+        return self._speech_end_t


 async def stream_sentences_to_tts(
@@ -323,10 +412,27 @@
     print(f"\nWrote bundle → {path}")


+async def load_smart_turn():
+    """Load the model and run it once, so the first real turn is not the slow one."""
+    smart_turn = create_smart_turn(SmartTurnConfig(enabled=True, threshold=SMART_THRESHOLD))
+    await smart_turn.warmup()
+    return smart_turn
+
+
 async def main() -> None:
+    ap = argparse.ArgumentParser()
+    ap.add_argument(
+        "--backend",
+        choices=("vad", "smart"),
+        default="smart",
+        help="vad: a long silence ends the turn. smart: a short one, if the model agrees.",
+    )
+    args = ap.parse_args()
+
     if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
         raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")

+    silence_ms = SMART_EARLY_SILENCE_MS if args.backend == "smart" else VAD_BASELINE_SILENCE_MS
     journal = InMemoryRingBuffer(capacity=10_000)
     transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))

@@ -334,14 +440,20 @@
         return create_stt("deepgram", sample_rate=24000, event_bus=EventBus())

     print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
+    print(f"Backend: {args.backend}. The VAD reports a pause after {silence_ms} ms of quiet.")
+
+    # Load the model while the microphone is still closed.
+    smart_turn = await load_smart_turn() if args.backend == "smart" else None
     try:
         async with AsyncExitStack() as resources:
             resources.push_async_callback(transport.disconnect)
             await transport.connect()

-            vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
+            vad = create_vad(VADConfig(min_silence_duration_ms=silence_ms))
             resources.push_async_callback(close_if_supported, vad)
-            detector = MiniTurnDetector(vad)
+            detector = MiniTurnDetector(
+                vad, silence_wait_ms=silence_ms, smart_turn=smart_turn, journal=journal
+            )

             client = AsyncOpenAI()
             resources.push_async_callback(close_if_supported, client)
@@ -351,13 +463,13 @@
             tts = create_tts("openai")
             resources.push_async_callback(close_if_supported, tts)

-            print("Ask for something that takes a few sentences. Ctrl-C to stop.\n")
+            print("Talk, and try stopping mid-sentence to think. Ctrl-C to stop.\n")
             try:
                 await collect_turns(transport, detector, stt_factory, client, tts, journal)
             except (KeyboardInterrupt, asyncio.CancelledError):
                 pass
     finally:
-        write_bundle(journal, SESSION_ID)
+        write_bundle(journal, f"{SESSION_ID}-{args.backend}")


 if __name__ == "__main__":
```

</details>
<!-- END auto:diff -->
