# Chapter 5 — The Blocking Agent

<!-- BEGIN auto:navigation -->
**Progress: 6 of 16** · [← Chapter 4 — VAD + Pre-roll](../04-vad-preroll/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 6 — Streaming Agent + Sentence TTS →](../06-streaming-agent/)
<!-- END auto:navigation -->

> Put a language model where the parrot was, then find out where the long silence after your question
> comes from, one step at a time.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 3 — Parrot, the Naive Way (optional, one minute)</summary>

Answer from memory, then run the check:

A bot replies when it has heard nothing new for 500 ms. Ten people each take one ordinary turn.
How many get cut off? How long would the bot have to wait before nobody is, and who pays for
that?

```bash
uv run python docs/teaching/03-parrot-naive/timeout_policy_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## Ask it a question and count

The parrot repeats you. Replace it with a language model (an LLM) and you have a voice agent. The
simplest way to do that is three waits in a row:

```python
text = "How does a rainbow form?"  # 1. wait for the transcript
reply = await blocking_agent(client, text)  # 2. wait for the whole answer
await speak(transport, reply, tts=tts)  # 3. wait for the voice
```

It is correct and easy to read, and it is probably what you would write first. Then you ask it how a
rainbow forms. You stop talking, and nothing happens. One second, two seconds. You start to wonder
whether it heard you, and as you say "hello?" it begins to answer.

In a chat window that pause would be a spinner. On a phone it is dead air, and people read dead air.
In ordinary conversation a late answer suggests that something is wrong, so a caller who asks "can
you move my booking?" and hears nothing starts to expect a no.

This chapter builds the slow version on purpose. You will hear the silence, and then take it apart.
Chapters 6 to 9 each remove one piece of what you find here.

## Prerequisites

- [Chapter 4](../04-vad-preroll/), for the detector that decides when your turn is over.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Check them with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if they live in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.

## Run it

Wear headphones, because the bot still hears itself on speakers.

```bash
uv run python docs/teaching/05-blocking-agent/main.py
```

Ask "What is the capital of France?" and count the seconds. Then ask "How does a rainbow form?
Explain it to a ten-year-old." and count again.

After every turn the script draws where the time went. You can see the same drawing without a
microphone or a key. Here the services are scripted and the clock is simulated, so the numbers are
round, and the turn itself runs through the chapter's real code:

```bash
uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py --draw
```

With a reply of two short sentences it prints:

```text
    end silence, then STT    ██████████████                             650 ms
    LLM, whole answer                      ████████████████████         900 ms
    TTS, first sound                                           ██████   250 ms
  (turn gap: 1150 ms — STT final → first audio accepted)
  (voice-to-voice gap: 1800 ms — your last sound → first audio)
```

A drawing like this is called a **waterfall**. Every bar starts where the previous one ended,
because every step waits for the previous one to finish. The user hears nothing until the last bar
is done.

## Reading the waterfall

There are two totals, and it matters which one you quote.

The **voice-to-voice gap** runs from your last sound to the bot's first. It is the silence you sat
through. The **turn gap** starts later, when the final transcript arrives, so it leaves out the time
spent making sure you had finished. It tells you how your agent and your voice are doing, and it
makes the bot look faster than it feels.

From top to bottom:

**End silence, then STT.** The first 500 ms are chapter 4's stop wait. Nothing is being computed.
The bot is giving you a chance to go on. Then STT hands over its last words. That part is short,
since STT has been transcribing all along and only the end of the sentence is left to do.

**LLM, whole answer.** The model has to write every word before the bot says the first one. The next
section is about this bar.

**TTS, first sound.** The time until the voice *starts*. `speak()` itself returns much later, when
all of the audio has been made and queued, but by then you are already listening. The script
therefore wraps the transport in a small `FirstAudioProbe` that notes the first chunk on its way
past.

The drawing misses a little at both ends. The detector can only estimate when your last sound was:
it subtracts the 500 ms wait, while chapter 4's trace showed the event arriving about 640 ms after
the sound. And the speaker collects about 60 ms of audio before it starts to play. The silence you
hear is about 0.2 seconds longer than the number on the screen.

## How a language model spends its time

An LLM writes in **tokens**, pieces of text that are often a short word or part of a longer one. A
hundred tokens is very roughly 75 English words. It produces them strictly one after another, and
that gives every answer the same timing:

```text
request sent |-------- first token: 400 ms --------|--|--|--|--|--|--|--|-- ... last token
              the model reads the whole prompt      one more token every 20 ms
```

**The first token** is slower than any other. Your request travels to the service, may wait in line,
and then the model has to read everything you sent: instructions, conversation so far, question. A
longer prompt makes this part longer. The answer's length does not matter yet, because the model
does not know it either. Published medians for current models lie [between about 375 and 650
ms](../how-voice-agents-work.md), and the slow turns are far worse: one table gives 536 ms as the
median of a model whose slowest one in twenty takes [1,771 ms or
more](https://voiceaiandvoiceagents.com/).

**Every token after that** takes about the same small time. So the rest of the wait is simply length
divided by speed:

```text
time for the whole answer = time to first token + tokens / tokens per second
```

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** End silence and STT take 650 ms. The model starts writing after 400 ms and then
> writes 50 tokens a second. The voice needs 250 ms to start. If the bot waits for the whole
> reply, how long is the silence for a 5-token reply, and for a 150-token one?
>
> ```bash
> uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py
> ```
>
> **Look for:** 1.4 s for 5 tokens and 4.3 s for 150, and only the LLM step grows.
>
> **Then explain:** Say which part of the LLM step the user has to wait for in any design, and
> which part only this bot makes them wait for.
<!-- END auto:offline-checkpoint -->

With those speeds, which are invented but reasonable, the LLM step comes to:

```text
   5 tokens   "Paris."                  400 +  100  =   500 ms
  25 tokens   two short sentences       400 +  500  =   900 ms
 150 tokens   a paragraph               400 + 3000  =  3400 ms
```

Now look at the code again:

<!-- BEGIN auto:snippet src=main.py symbol=blocking_agent -->
```python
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
```
<!-- END auto:snippet -->

`create()` returns when the last token has been written. After 400 ms there was already a word to
say, and after a second or so there was a complete sentence. This function holds on to it until the
paragraph is done. For "Paris." that hardly matters. For the rainbow it adds three seconds of
silence, and through most of them the bot is sitting on a finished sentence.

The line `reasoning_effort="none"` matters too. Some models can think before they answer, and they
do it by writing tokens that you never see. At 50 tokens a second, 200 hidden tokens are 4 seconds
of silence before the first visible word.

## Write for the ear

Since the length of the answer decides the length of the silence, the prompt is the cheapest way to
make this bot faster. It also has to change for another reason: the answer will be heard, and
hearing works differently from reading.

A reader can skim a list, jump back, and stop when they have enough. A listener gets one word at a
time at somebody else's pace. At an ordinary 160 words a minute, a 40-word answer takes 15 seconds
to say and a 200-word answer takes 75. Anything the model formats for a screen gets lost or read
aloud: bold markers, bullets, links.

"Keep it brief", which this script uses, leaves the model to guess what brief means. Say how many
sentences, and what kind. OpenAI's guide to prompting voice models suggests [one or two short
sentences](https://platform.openai.com/docs/guides/realtime-models-prompting) for a direct answer.
For example:

```text
You are talking to someone on the phone. Give the answer first, in one or two short sentences.
Use plain spoken words: no lists, headings, links or symbols. Say numbers the way a person would.
If there is more to tell, offer it and let them ask.
```

Exercise 1 has you measure the difference.

## Deaf while it thinks

There is a second problem that the waterfall does not show. Look at who is waiting. The loop in
<!-- auto:linkhash src=main.py symbol=collect_turns -->[`collect_turns`](./main.py#L264-L296) reads
the microphone, and in the middle of that loop it calls `await run_turn(...)`. Until the reply has
been written and turned into sound, nobody reads the microphone. On a long reply that takes most of
the playback too: `speak()` stays at most about 5 seconds ahead of the speaker, so it returns only
shortly before the last word.

The sound is not gone at once. The transport keeps the first 4 seconds in a queue and drops whatever
arrives after that. So if you say "actually, make that Lyon" while the bot is thinking about Paris,
this happens:

1. The bot answers about Paris.
2. The loop comes back, finds your correction in the queue, and takes it for something you just
   said.
3. It replies to your correction, after an answer you no longer wanted.

Quiet fills the queue as well as speech does. Anything you say later than 4 seconds after the bot
stopped listening is lost, and so is the end of a sentence that runs past that point.

`await` is not at fault. It lets other tasks run. There just are no other tasks here: one loop does
the listening, the thinking and the speaking in turn. A bot that can be interrupted needs one task
that always listens. [Chapter 9](../09-interruption/) builds that.

## It forgets you every time

Ask "What is the capital of France?" and then "How many people live there?" The second answer will
be a question or a guess. The model keeps nothing between calls. It sees only the messages you send,
and `blocking_agent` sends two: the instructions and your latest sentence. "There" refers to
nothing.

A real agent sends the conversation so far every time. That makes the prompt longer with every turn,
and with it the wait for the first token. Deciding what goes into that history is a subject of its
own once users interrupt. [Chapter 14](../14-bring-your-own-agent/) is about who keeps it.

## How EasyCat does it

| This chapter | EasyCat | What that prevents |
|---|---|---|
| waits for the whole answer | reads the agent's text as it is written and sends it on sentence by sentence (`session/_turn_runner.py`, `session/_tts_scheduler.py`) | seconds of silence that grow with the answer |
| one loop does everything | the microphone has its own task for the whole call (`session/_audio_router.py`) | a bot that is deaf while it thinks |
| waits for the LLM as long as it takes | gives up after `TimeoutConfig.agent_timeout`, 30 seconds by default (`timeouts.py`) | a call that hangs on a stuck request |
| no memory | the agent framework keeps the conversation, and EasyCat corrects it after an interruption | "How many people live where?" |
| prints its own waterfall | `uv run easycat bundles show PATH` prints one per turn | guessing which step is slow |

One warning. If the agent you give EasyCat is a plain function that returns a finished string,
EasyCat gets the text all at once and has nothing to send early. You are back in this chapter. To
gain from streaming, the agent itself has to stream.

When you read EasyCat's numbers, check where the clock starts. `turn_total_latency_ms` begins when
the turn has been declared over, so like the turn gap it leaves out the silence before that.

## Try breaking it

- **Ask for a three-minute story.** Watch the LLM bar push everything else to the edge.
- **Say "stop" during the answer.** Nothing stops. After a short answer, "stop" becomes your next
  question. During the story it is lost, because the microphone queue was full long before.
- **Correct yourself while it thinks.** Ask for the capital of France, and one second later say
  "sorry, of Spain". Listen to the order of the answers, and to how little the second one has to go
  on.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

The waterfall shows three ways to a shorter silence, and one thing no speed can fix:

- Use the first sentence while the rest is being written: [chapter 6](../06-streaming-agent/).
- Say something useful when the wait cannot be avoided: [chapter 7](../07-tools/).
- Decide sooner that the user has finished: [chapter 8](../08-smart-turn/).
- Keep listening the whole time, and stop when asked: [chapter 9](../09-interruption/).

Chapter 6 comes first because it removes the biggest bar.

## What changed in the code

- `blocking_agent` calls the LLM and returns the finished text.
- `run_turn` replaces the parrot: transcript, LLM, TTS, one after the other.
- `FirstAudioProbe` sits in front of the transport and notes when the first chunk goes through.
- One TTS provider lives for the whole call, so its connection is not reopened for every reply.
- The journal has a record for each step, and `turn.gap` with both totals.
- `print_waterfall` draws them.

<!-- BEGIN auto:diff prev=04-vad-preroll src=main.py -->
<details markdown="1">
<summary>Every line that changed since <code>04-vad-preroll/main.py</code></summary>

```diff
--- docs/teaching/04-vad-preroll/main.py
+++ docs/teaching/05-blocking-agent/main.py
@@ -1,19 +1,17 @@
-"""Chapter 4 — VAD + pre-roll.
-
-The same parrot as chapter 3, but it listens to the microphone instead of
-watching for text. A voice activity detector (VAD) says when speech starts
-and stops, and a small buffer keeps the sound from just before it noticed.
-
-    uv run python docs/teaching/04-vad-preroll/main.py
-    uv run python docs/teaching/04-vad-preroll/main.py --no-preroll
-    uv run python docs/teaching/04-vad-preroll/main.py --end-silence-ms 200
-
-``vad_trace.py`` shows the same ideas without a microphone or any key.
+"""Chapter 5 — The blocking agent.
+
+Chapter 4's pipeline with a language model where the parrot was. It waits for
+the model's whole answer before it makes a sound, so the longer the answer, the
+longer the silence. After each turn it draws where that silence went.
+
+    uv run python docs/teaching/05-blocking-agent/main.py
+
+``gap_decomposition_probe.py`` shows the same drawing without a key or microphone.
 
 Dependencies:
     uv sync --extra quickstart --extra deepgram --group dev
-    export OPENAI_API_KEY=...      # OpenAI TTS
-    export DEEPGRAM_API_KEY=...    # Streaming STT
+    export OPENAI_API_KEY=...
+    export DEEPGRAM_API_KEY=...
     uv run easycat doctor
     uv run easycat doctor --env-file .env         # if keys live in .env
     uv run easycat doctor --env-file .env --json  # for parseable checks
@@ -22,7 +20,6 @@
 
 from __future__ import annotations
 
-import argparse
 import asyncio
 import collections
 import os
@@ -31,33 +28,35 @@
 from contextlib import AsyncExitStack
 from pathlib import Path
 
+from openai import AsyncOpenAI
+
 from easycat import LocalTransportConfig
 from easycat.audio_format import PCM16_MONO_24K, AudioChunk
 from easycat.debug.export import export_debug_bundle
-from easycat.events import EventBus, STTEventType, VADStartSpeaking, VADStopSpeaking
+from easycat.events import (
+    EventBus,
+    STTEventType,
+    VADStartSpeaking,
+    VADStopSpeaking,
+)
 from easycat.recipes import speak
 from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
 from easycat.runtime.capabilities import close_if_supported
 from easycat.stt.factory import STTProviderConfig, create_stt_provider
 from easycat.transports.local import LocalTransport
+from easycat.tts.factory import TTSProviderConfig, create_tts_provider
 from easycat.vad import VADConfig
 from easycat.vad.factory import create_vad
 
 END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
 PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
+MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"
+SESSION_ID = f"ch05-blocking-{int(time.time())}"
 
 
 class MiniTurnDetector:
-    """Turn a stream of microphone chunks into turns.
-
-    Yields one tagged event at a time:
-
-        ("speech_started", None)   once per turn, when the VAD is sure
-        ("frame",          chunk)  the pre-roll first, then live audio
-        ("speech_ended",   time)   once per turn; ``time`` is our estimate of
-                                   when the user's last sound happened
-    """
+    """Same as chapter 4."""
 
     def __init__(
         self,
@@ -90,100 +89,205 @@
                 self._preroll.append(chunk)
 
 
-def record_delivery(
-    journal: InMemoryRingBuffer,
-    *,
-    session_id: str,
-    text: str,
-    accepted_chunks: int,
-    rejected_chunks: int,
-) -> None:
-    """Record how much of the reply the transport took. Chapter 9 uses this."""
+class FirstAudioProbe:
+    """Pass audio through to the speaker and note when the first chunk went."""
+
+    def __init__(self, transport) -> None:
+        self._transport = transport
+        self.first_audio_at: float | None = None
+
+    async def send_audio(self, chunk: AudioChunk) -> bool:
+        accepted = await self._transport.send_audio(chunk)
+        normalized = accepted is None or bool(accepted)
+        if normalized and self.first_audio_at is None:
+            self.first_audio_at = time.monotonic()
+        return normalized
+
+    def pending_playout_ms(self) -> float:
+        """How much sound the speaker still has to play. ``speak`` asks before each chunk."""
+        return self._transport.pending_playout_ms()
+
+
+def span(journal: InMemoryRingBuffer, name: str, t0: float, **extra) -> None:
+    """Record how long one step took, from ``t0`` until now."""
+    elapsed_ms = (time.monotonic() - t0) * 1000
     journal.append(
         kind=JournalRecordKind.EVENT,
-        name="parrot.delivery",
-        session_id=session_id,
+        name=name,
+        session_id=SESSION_ID,
+        data={"stage": name.split(".")[1], "elapsed_ms": elapsed_ms, **extra},
+    )
+
+
+async def blocking_agent(client: AsyncOpenAI, user_text: str) -> str:
+    """Send the user's words, wait for the whole answer, return it."""
+    resp = await client.chat.completions.create(
+        model=MODEL,
+        reasoning_effort="none",
+        messages=[
+            {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
+            {"role": "user", "content": user_text},
+        ],
+    )
+    return resp.choices[0].message.content or ""
+
+
+def print_waterfall(steps: list[tuple[str, float]]) -> None:
+    """Draw where the silence went: one bar per step, each starting where the last ended."""
+    total = sum(ms for _, ms in steps) or 1.0
+    elapsed = 0.0
+    for name, ms in steps:
+        left, right = round(40 * elapsed / total), round(40 * (elapsed + ms) / total)
+        print(f"    {name:<25}{' ' * left}{'█' * (right - left):<{40 - left}} {ms:5.0f} ms")
+        elapsed += ms
+
+
+def print_missing_gap(accepted_chunks: int, rejected_chunks: int) -> None:
+    """Say why there was no first sound to time, instead of printing a made-up number."""
+    if accepted_chunks:
+        print("  (turn gap unavailable — accepted TTS audio had no timestamp)")
+    elif rejected_chunks:
+        print(f"  (turn gap unavailable — transport rejected all {rejected_chunks} TTS chunks)")
+    else:
+        print("  (turn gap unavailable — TTS produced no audio)")
+
+
+async def run_turn(
+    transport, stt, client, tts, journal, estimated_speech_end_t: float | None = None
+) -> None:
+    """Collect the transcript, ask the LLM, speak the reply. One step at a time.
+
+    ``estimated_speech_end_t`` is the detector's estimate of the user's last sound.
+    """
+    # A turn can yield several FINAL segments; join them (as chapter 4
+    # does) and stamp the gap start at the last one.
+    finals: list[str] = []
+    stt_final_t = None
+    async for event in stt.events():
+        if event.type == STTEventType.FINAL:
+            if event.text.strip():
+                finals.append(" ".join(event.text.split()))
+            stt_final_t = time.monotonic()
+    final_text = " ".join(finals)
+
+    if not final_text.strip() or stt_final_t is None:
+        return
+
+    print(f"  user: {final_text!r}")
+
+    # Step 1: our own code, between the transcript and the LLM call. Next to nothing.
+    agent_dispatch = time.monotonic()
+    span(
+        journal,
+        "stage.stt_to_agent",
+        stt_final_t,
+        at_ms=(agent_dispatch - stt_final_t) * 1000,
+    )
+
+    # Step 2: the LLM. We wait for the last token before doing anything with the first.
+    agent_start = time.monotonic()
+    reply = await blocking_agent(client, final_text)
+    agent_end = time.monotonic()
+    span(
+        journal,
+        "stage.agent.execute",
+        agent_start,
+        prompt=final_text,
+        reply=reply,
+    )
+
+    # Step 3: TTS. ``speak`` returns once the whole reply has been queued, long after
+    # the user starts to hear it, so the probe notes the first chunk on its way past.
+    tts_start = time.monotonic()
+    print(f"  bot:  {reply!r}")
+    audio_probe = FirstAudioProbe(transport)
+    accepted_chunks, rejected_chunks = await speak(audio_probe, reply, tts=tts)
+    tts_end = time.monotonic()
+    first_audio_t = audio_probe.first_audio_at
+    tts_first_audio_ms = None if first_audio_t is None else (first_audio_t - tts_start) * 1000
+    tts_enqueue_ms = (tts_end - tts_start) * 1000
+    span(
+        journal,
+        "stage.tts.execute",
+        tts_start,
+        text=reply,
+        first_audio_ms=tts_first_audio_ms,
+        enqueue_ms=tts_enqueue_ms,
+        accepted_chunks=accepted_chunks,
+        rejected_chunks=rejected_chunks,
+    )
+
+    total_gap = None if first_audio_t is None else (first_audio_t - stt_final_t) * 1000
+    speech_end_to_stt_final = (
+        None if estimated_speech_end_t is None else (stt_final_t - estimated_speech_end_t) * 1000
+    )
+    v2v_gap = (
+        None
+        if first_audio_t is None or estimated_speech_end_t is None
+        else (first_audio_t - estimated_speech_end_t) * 1000
+    )
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="turn.gap",
+        session_id=SESSION_ID,
         data={
-            "stage": "parrot",
-            "committed_text": text,
-            "accepted_chunks": accepted_chunks,
-            "rejected_chunks": rejected_chunks,
-            "t_ms": time.monotonic() * 1000,
+            "stage": "turn",
+            "total_gap_ms": total_gap,
+            "estimated_speech_end_to_first_audio_ms": v2v_gap,
+            "estimated_speech_end_to_stt_final_ms": speech_end_to_stt_final,
+            "stt_to_agent_ms": (agent_dispatch - stt_final_t) * 1000,
+            "agent_ms": (agent_end - agent_start) * 1000,
+            "tts_ms": tts_first_audio_ms,
+            "tts_enqueue_ms": tts_enqueue_ms,
+            "tts_accepted_chunks": accepted_chunks,
+            "tts_rejected_chunks": rejected_chunks,
+            "text": reply,
         },
     )
+    if total_gap is None:
+        print_missing_gap(accepted_chunks, rejected_chunks)
+        return
     if rejected_chunks:
-        print(
-            "  transport rejected "
-            f"{rejected_chunks}/{accepted_chunks + rejected_chunks} audio chunks"
-        )
-
-
-async def parrot(
-    transport,
-    stt_factory,
-    detector: MiniTurnDetector,
-    journal: InMemoryRingBuffer,
-    session_id: str,
-) -> None:
-    """For each turn: stream its audio to STT, join the finals, say them back."""
+        print(f"  (playback queue full: {rejected_chunks} chunks of the reply were dropped)")
+    steps = [
+        ("LLM, whole answer", (agent_end - agent_dispatch) * 1000),
+        ("TTS, first sound", total_gap - (agent_end - stt_final_t) * 1000),
+    ]
+    if speech_end_to_stt_final is not None:
+        steps.insert(0, ("end silence, then STT", speech_end_to_stt_final))
+    print_waterfall(steps)
+    print(f"  (turn gap: {total_gap:.0f} ms — STT final → first audio accepted)")
+    if v2v_gap is not None:
+        print(f"  (voice-to-voice gap: {v2v_gap:.0f} ms — your last sound → first audio)")
+
+
+async def collect_turns(transport, detector, stt_factory, client, tts, journal) -> None:
+    """Stream turns and close every per-turn STT, including on cancellation."""
     stt = None
-    collected_final = ""
-
     try:
         async for tag, chunk in detector.frames(transport.receive_audio()):
             if tag == "speech_started":
                 if stt is None:
                     stt = stt_factory()
                     await stt.start_stream()
-                    collected_final = ""
-                    journal.append(
-                        kind=JournalRecordKind.EVENT,
-                        name="turn.started",
-                        session_id=session_id,
-                        data={"stage": "turn", "t_ms": time.monotonic() * 1000},
-                    )
-
             elif tag == "frame" and stt is not None:
                 await stt.send_audio(chunk)
-
             elif tag == "speech_ended" and stt is not None:
-                # Ending the stream makes STT send whatever it still owes us.
-                # One turn can yield several FINAL segments, each with only its
-                # own words, so join them. If the VAD was fooled by a noise, no
-                # FINAL arrives and the parrot stays quiet.
                 active_stt = stt
-                finals: list[str] = []
                 try:
                     await active_stt.end_stream()
-                    async for event in active_stt.events():
-                        if event.type == STTEventType.FINAL and event.text.strip():
-                            finals.append(" ".join(event.text.split()))
-                    collected_final = " ".join(finals)
+                    # Nobody reads the microphone until this returns.
+                    await run_turn(
+                        transport,
+                        active_stt,
+                        client,
+                        tts,
+                        journal,
+                        estimated_speech_end_t=chunk,
+                    )
                 finally:
                     stt = None
                     await close_if_supported(active_stt)
-
-                journal.append(
-                    kind=JournalRecordKind.EVENT,
-                    name="turn.ended",
-                    session_id=session_id,
-                    data={
-                        "stage": "turn",
-                        "t_ms": time.monotonic() * 1000,
-                        "text": collected_final,
-                    },
-                )
-
-                if collected_final.strip():
-                    print(f"  → parrot: {collected_final!r}")
-                    accepted_chunks, rejected_chunks = await speak(transport, collected_final)
-                    record_delivery(
-                        journal,
-                        session_id=session_id,
-                        text=collected_final,
-                        accepted_chunks=accepted_chunks,
-                        rejected_chunks=rejected_chunks,
-                    )
     finally:
         if stt is not None:
             try:
@@ -201,29 +305,8 @@
 
 
 async def main() -> None:
-    parser = argparse.ArgumentParser(description="A parrot that waits for you to stop talking.")
-    parser.add_argument(
-        "--no-preroll",
-        action="store_true",
-        help="Throw away the sound from before the VAD noticed you.",
-    )
-    parser.add_argument(
-        "--end-silence-ms",
-        type=int,
-        default=END_SILENCE_MS,
-        help="Quiet needed before a turn is over (default: %(default)s).",
-    )
-    args = parser.parse_args()
-
-    oai_key = os.getenv("OPENAI_API_KEY")
-    dg_key = os.getenv("DEEPGRAM_API_KEY")
-    if not oai_key or not dg_key:
-        raise SystemExit("Set OPENAI_API_KEY (TTS) and DEEPGRAM_API_KEY (STT).")
-
-    preroll = 0 if args.no_preroll else PREROLL_FRAMES
-    session_id = f"ch04-vad-{'nopreroll' if args.no_preroll else 'preroll'}-{int(time.time())}"
-    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
-    print(f"Pre-roll: {preroll * 20} ms. End silence: {args.end_silence_ms} ms.")
+    if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
+        raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")
 
     journal = InMemoryRingBuffer(capacity=10_000)
     transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))
@@ -232,29 +315,38 @@
         return create_stt_provider(
             STTProviderConfig(
                 provider="deepgram",
-                api_key=dg_key,
+                api_key=os.environ["DEEPGRAM_API_KEY"],
                 params={"sample_rate": 24000, "event_bus": EventBus()},
             )
         )
 
+    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
     try:
         async with AsyncExitStack() as resources:
             resources.push_async_callback(transport.disconnect)
             await transport.connect()
 
-            vad = create_vad(VADConfig(min_silence_duration_ms=args.end_silence_ms))
+            vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
             resources.push_async_callback(close_if_supported, vad)
-            detector = MiniTurnDetector(
-                vad, preroll_frames=preroll, silence_wait_ms=args.end_silence_ms
+            detector = MiniTurnDetector(vad)
+
+            client = AsyncOpenAI()
+            resources.push_async_callback(close_if_supported, client)
+
+            # One TTS provider for the whole call. Opening a new connection for
+            # every reply would add its set-up time to every silence.
+            tts = create_tts_provider(
+                TTSProviderConfig(provider="openai", api_key=os.environ["OPENAI_API_KEY"])
             )
-
-            print("Speak. The parrot answers when you stop. Ctrl-C to quit.")
+            resources.push_async_callback(close_if_supported, tts)
+
+            print("Ask something that needs a long answer. Count the silence.\n")
             try:
-                await parrot(transport, stt_factory, detector, journal, session_id)
+                await collect_turns(transport, detector, stt_factory, client, tts, journal)
             except (KeyboardInterrupt, asyncio.CancelledError):
                 pass
     finally:
-        write_bundle(journal, session_id)
+        write_bundle(journal, SESSION_ID)
 
 
 if __name__ == "__main__":
```

</details>
<!-- END auto:diff -->
