# Chapter 6 — Streaming Agent + Sentence TTS

<!-- BEGIN auto:navigation -->
**Progress: 7 of 16** · [← Chapter 5 — The Blocking Agent](../05-blocking-agent/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 7 — Tools, Mid-stream →](../07-tools/)
<!-- END auto:navigation -->

> Say the first sentence of a reply while the model is still writing the rest, and learn which
> replies that helps and which it does not.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 4 — VAD + Pre-roll (optional, one minute)</summary>

Answer from memory, then run the check:

Someone says "hello". The VAD wants 250 ms of speech before it is sure, and only then does
sound go to STT. Which part of the word gets through? How much of the past must you keep to
save all of it: 250 ms, 300 ms, or more?

```bash
uv run python docs/teaching/04-vad-preroll/preroll_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## The finished sentence that nobody hears

Ask chapter 5's bot how a rainbow forms, and you wait until the whole explanation has been written.
Look at what happens during that wait. Suppose the model needs 400 ms to start and then writes one
token, a short word or a piece of a longer one, every 20 ms. It answers in five sentences, 49 tokens
in all:

```text
   400 ms   the model starts to write
   620 ms   "A rainbow needs sun and rain at the same time."   sentence 1 is finished
   780 ms   "Sunlight bends as it enters each raindrop."       sentence 2 is finished
     ...
  1380 ms   the last word of sentence 5
```

At 620 ms there is a complete sentence, and chapter 5 sits on it for another 760 ms. That sentence
takes about three seconds to say. While you listen to it, the model has far more time than it needs
to write the other four.

So hand it over right away. As soon as the first sentence is complete, the voice starts on it, and
the model keeps writing. Two steps that used to wait for each other now run at the same time. That
is called **overlap**. You have used it since chapter 2, where STT works while you are still talking.

Here is the same reply both ways. Read each row from left to right. One column is 100 ms, a dot is
waiting, and the digits say which piece of text is being turned into sound:

```text
whole reply at once: first audio after 1630 ms
  seconds       0         1         2         3         4         5
  model writes  ....wwwwwwwwww
  voice makes                 ..1111111111111111111111111111111111111111111>
  you hear                      1111111111111111111111111111111111111111111>

sentence by sentence: first audio after 870 ms
  seconds       0         1         2         3         4         5
  model writes  ....wwwwwwwwww
  voice makes         ...1111111111..2222222222..333333333333...44444444444>
  you hear               11111111111111111111111111111122222222222222222222>
```

The model is exactly as fast in both. What changed is that `voice makes` begins underneath the
`w`s instead of after them, and you hear the bot 760 ms sooner.

There is a second overlap in the lower picture. The voice makes sentence 1 in about a second, while
you need three seconds to hear it. By then sentence 2 is ready and waiting in the speaker's queue,
and sentence 3 is on its way, so you hear no gap between them.

## Prerequisites

- [Chapter 5](../05-blocking-agent/), for the waterfall and for how a model spends its time.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Check them with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if they live in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below. A script can read the
  result of `uv run easycat doctor --env-file .env --json`.
- Live runs may incur charges and send your audio and transcripts to those providers:
  review your billing and usage limits and their provider data-handling policies, and use
  non-sensitive test content.

## Run it

Wear headphones, because the bot still hears itself on speakers.

```bash
uv run python docs/teaching/06-streaming-agent/main.py
```

Ask the same two questions as in chapter 5. "How does a rainbow form? Explain it to a ten-year-old."
should start much sooner than it did. "What is the capital of France?" should feel the same as
before. The next section explains why.

After each reply the script prints the same two totals as chapter 5: the turn gap, which starts at
the final transcript, and the voice-to-voice gap, which starts at your last sound.

The drawings on this page come from a program that needs no microphone and no key. The model, the
voice and the speaker are fakes with fixed speeds. The code that splits and speaks the reply is the
real code from this chapter:

```bash
uv run python docs/teaching/06-streaming-agent/overlap_probe.py --draw
```

## What decides when you hear the first word

Counting from the final transcript, three waits still come one after another:

```text
first audio = time to first token  +  tokens in the first piece x time per token  +  voice start-up

whole reply     400 ms  +  49 x 20 ms  +  250 ms  =  1630 ms
by sentence     400 ms  +  11 x 20 ms  +  250 ms  =   870 ms
```

Only the middle part changed. It used to be the length of the reply, and now it is the length of the
first sentence. You can read off what streaming does and does not do for you:

- **It takes the length of the reply out of the wait.** Five sentences or fifty, the first word
  comes at the same moment.
- **It does nothing for a reply of one sentence.** "The capital of France is Paris." is 7 tokens
  either way, so both versions take 790 ms.
- **It does nothing for a reply whose first sentence is the whole reply.** "The capital of France is
  Paris, which sits on the river Seine and has about two million residents inside the city limits."
  has one full stop, at the very end. Again both versions take equally long.
- **It leaves the other two parts alone.** The model takes as long as before to start, and so does
  the voice. The silence before the final transcript is still there as well: the bot's 500 ms wait
  to make sure you had finished, plus the time STT needs to finish the text.

That last point is worth keeping in mind when your own numbers disappoint you. In this example 650
of the 870 ms cannot be streamed away.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** Four replies are spoken whole and then sentence by sentence: one short sentence,
> five sentences, `Sure!` plus a long sentence, and one long sentence. Which of them start sooner
> by sentence, and which one has a hole in the middle?
>
> ```bash
> uv run python docs/teaching/06-streaming-agent/overlap_probe.py
> ```
>
> **Look for:** five sentences start 760 ms sooner and `Sure!` starts 480 ms sooner with a 147 ms
> hole; the two single sentences gain nothing.
>
> **Then explain:** Say what has to be true of a reply before streaming can help it, and what the
> voice was doing during the hole.
<!-- END auto:offline-checkpoint -->

## The hole after "Sure!"

Models like to open with a short, friendly word. "Sure!" is a complete sentence, so it goes to the
voice at once, and you hear something after only 690 ms. Then this happens:

```text
sentence by sentence: first audio after 690 ms
  seconds       0         1         2         3         4         5
  model writes  ....wwwww
  voice makes       ...1 ...222222222222222222222222222
  you hear             111__22222222222222222222222222222222222222222222222>
```

"Sure!" takes a third of a second to say. The next sentence has 24 tokens, which take 480 ms to
write, and after that the voice needs its 250 ms to start. The speaker runs out of sound first. You
hear "Sure!", a hole of about 150 ms, and then the answer.

This is a race between the sound still waiting to be played and the next piece being made. Normally
it is not close, because a sentence of ordinary length lasts two or three seconds and the next one
is ready in less than one. A very short first piece turns it into a close race, and then a slow
moment on the model's side is enough to lose it. If the model stalls for two seconds after
"Sure!", most of that time is silent, and it sounds as if the bot has lost its thread.

Notice that the score looks good: 690 ms is the best first-audio time on this page. Time to first
audio says nothing about whether the sound that follows is whole. The simplest cure is in the
prompt: tell the model to begin with the answer.

## How big should a piece be?

If sooner is better, why wait for a sentence at all? The voice could start on the very first word.

It could, and it would sound wrong. Chapter 3 mentioned **prosody**, the melody and rhythm of
speech. The melody of a word depends on the words after it. In English the voice usually falls at
the end of a statement and stays up when there is more to come, as in "I'd go, but...". A TTS
service that has been given only "I'd go" has no way of knowing which of the two it is reading, so
it guesses. Do this for every word and the result sounds like someone reading out a list. In
[one study](https://arxiv.org/pdf/2009.02035), even a voice that could see two words ahead was rated
clearly worse than one that saw the whole sentence.

So the size of the piece trades waiting against sound. For the long sentence about Paris:

| Hand over after | Wait for the model to write it | How it sounds |
|---|---|---|
| one word | 20 ms | every word is a recording of its own |
| a clause, up to the first comma | 140 ms | usually fine, because people pause at commas too |
| a sentence | 480 ms | natural, since the whole melody is known |
| the whole reply | grows with the reply | natural |

A sentence is the common choice, and it is what this chapter does. EasyCat makes one exception, for
the first piece only. You will see it below.

## Where does a sentence end?

Splitting at full stops seems good enough until the bot says this:

```text
Dr. Smith arrives at 3.30 p.m. today.
```

There are five full stops here, and only the last one ends the sentence. Split at each of them and
the listener hears "Doctor." Pause. "Smith arrives at three."

The text also arrives in fragments, which makes it harder. After `It costs $3.` the next token might
be `50`. You cannot tell from what you have. The splitter has to say "not sure yet" and wait for one
more token.

The chapter uses EasyCat's own `split_at_sentence_boundaries`. It returns two strings: the text that
is certainly complete, and the rest.

```python
split_at_sentence_boundaries("Dr. Smith arrives at 3.30 p.m. today. Bring")
# ("Dr. Smith arrives at 3.30 p.m. today. ", "Bring")

split_at_sentence_boundaries("It costs $3.")
# ("", "It costs $3.")
```

## Two tasks and a queue

In chapter 5 one function waited for the model and then for the voice. Now there are two functions
that run at the same time. The writer reads the model's stream and puts sentences into a queue. The
drain takes sentences out of the queue and speaks them.

This is the core of the writer,
<!-- auto:linkhash src=main.py symbol=stream_sentences_to_tts -->[`stream_sentences_to_tts`](./main.py#L96-L154),
without its journal records:

```python
buffer = ""
async for chunk in stream:
    buffer += chunk.choices[0].delta.content or ""
    ready, buffer = split_at_sentence_boundaries(buffer)
    if ready.strip():
        await sentence_queue.put(strip_markdown(ready).strip())
if buffer.strip():  # the model may stop without a final full stop
    await sentence_queue.put(strip_markdown(buffer).strip())
await sentence_queue.put(None)  # nothing more to say
```

The `if` after the loop is easy to forget. Without it, a reply that ends in "see you at 7" loses its
last sentence, because the splitter is still waiting to see what follows.

The drain, <!-- auto:linkhash src=main.py symbol=drain_sentences_to_speaker -->[`drain_sentences_to_speaker`](./main.py#L157-L206),
speaks one sentence at a time and in order. `transport.send_audio` puts a chunk of sound into the
speaker's queue and returns at once, without waiting for it to be played. That is why the drain can
make sentence 2 while you are still listening to sentence 1.

`run_turn` starts both:

```python
async with asyncio.TaskGroup() as tasks:
    tasks.create_task(stream_sentences_to_tts(client, final_text, sentence_queue, journal))
    drain = tasks.create_task(drain_sentences_to_speaker(tts, transport, sentence_queue, journal))
first_audio_t, accepted_chunks, rejected_chunks = drain.result()
```

Think about what happens when the connection to the model breaks after two sentences. The writer
fails and never puts its `None` into the queue. The drain would wait for a third sentence forever.
`TaskGroup` prevents that: when one task fails, it cancels the other and passes the error on.

Being ahead of the listener has a limit. The local transport holds 10 seconds of sound. Ask for a
three-minute story, and the voice will be further ahead than that before long. The transport then
refuses chunks, and part of the story is missing. Chapter 5 was spared this because `speak()` waits
whenever it is 5 seconds ahead of the speaker. The drain just keeps sending, and the script counts
what was refused as `tts_rejected_chunks` in the `turn.gap` record.

## Clean text for the ear

Models trained on chat like to write `**bold**` and bullet lists. A voice may read the asterisks out
loud or stumble over them, so the writer passes every sentence through `strip_markdown`.

Working sentence by sentence has a side effect here. In `This is **very bold. Really.** Yes.` the
opening asterisks and the closing ones land in different pieces. Each piece on its own has asterisks
without a partner, `strip_markdown` leaves those alone because they could be ordinary text, and the
voice gets them. The real fix is again in the prompt, where you ask for spoken sentences without
formatting. Cleaning up afterwards is a safety net.

## Measure your own run

The fake model is always equally fast. Yours is not. When you stop the script it saves a bundle and
prints its path. Pass that path to:

```bash
uv run python docs/teaching/06-streaming-agent/measure_start.py PATH
uv run python docs/teaching/06-streaming-agent/measure_start.py PATH --draw
```

`--draw` prints the `model writes` and `voice makes` rows for every turn you spoke. Without it you
get numbers, and the interesting one is `first_audio_before_model_done_ms`. It is the overlap: how
long before the model's last token you could already hear the reply. For the fake rainbow it would be
510 ms. For "The capital of France is Paris." it would be -250 ms, which means that the model was
done first and nothing overlapped.

Real services vary a lot from one request to the next. Ask the same question at least three times
and compare the middle values.

## How EasyCat does it

| This chapter | EasyCat | What that prevents |
|---|---|---|
| two tasks with a queue between them | the same two tasks, started by `TurnRunner.run_streaming_agent` in `session/_turn_runner.py`. Its queue holds at most 64 pieces | a model that writes far ahead of the voice and fills up memory |
| every piece is a full sentence | the first piece may end at a comma, semicolon or colon once it has 12 characters (`split_first_clause` in `text/sentences.py`) | a long first sentence that delays the first word |
| a sentence without any comma is waited for | the first piece is also cut at a space after about 48 characters | the same, when there is no punctuation at all |
| markdown is stripped piece by piece | with `strip_markdown=True`, a piece is held back until an open `**` has been closed | asterisks that get read out loud |
| the drain sends sound as fast as it is made | on a microphone or WebRTC session, sound goes out at most about 5 seconds ahead of playback, and the rest waits in the session's own queue (`session/_audio_router.py`) | a long story with pieces missing |

The second row is worth a number. The long sentence about Paris takes 1,130 ms to first audio in
this chapter, because it has to be written to its end. EasyCat sends "The capital of France is
Paris," as soon as the comma arrives. With the same fake model and voice, that gives 790 ms. The
break falls where a speaker would pause anyway, and only the opening is cut short, when the user is
waiting. After that EasyCat goes back to whole sentences.

EasyCat does not cure "Sure!". It looks for a first clause and finds no comma yet, so it falls back to
whole sentences, and "Sure!" is one. It still goes out alone. (In exercise 3 you use
`split_first_clause` without that fallback.) But the next piece may then end at the comma, which
brings it in sooner and shrinks the hole from 147 ms to 28. The prompt is still the better place to
fix it.

`strip_markdown` is off by default. When you turn it on, it also changes the text that EasyCat
reports as the agent's reply and keeps in the conversation, so a transcript on screen loses its
formatting too.

One thing EasyCat does no differently: it makes one piece at a time. It does not ask the voice for
sentence 2 until sentence 1 has been made. With a voice that is several times faster than speech,
that is enough to stay ahead.

## Try breaking it

- **Ask "What is two plus two?"** Compare the turn gap with chapter 5's. There should be no real
  difference, because there is nothing to overlap.
- **Ask for a three-minute story.** Listen for the place where it jumps. Then look at
  `tts_rejected_chunks` in the bundle.
- **Say "Begin your answer with just the word Sure, then explain how tides work."** Listen for the
  hole. If you don't hear one, ask again. It depends on how fast the model is at that moment.
- **Interrupt it.** It still cannot hear you, and now it has even more sound queued up.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

The bot now starts quickly, as long as the model can answer from what it knows. Ask it about today's
weather and it has to look something up first. During that time there is no sentence to stream, and
the silence is back. [Chapter 7](../07-tools/) is about that silence.

After that, [chapter 8](../08-smart-turn/) shortens the wait before the transcript, and
[chapter 9](../09-interruption/) lets the user interrupt.

## What changed in the code

- `blocking_agent` became `stream_sentences_to_tts`. It passes sentences on while the model writes.
- `speak` became `drain_sentences_to_speaker`. It takes sentences from a queue until it finds
  `None`.
- `run_turn` starts both at once in a `TaskGroup`.
- The journal marks the model's first token, every sentence, and the model's last token. The
  `measure_start.py` script reads those records, so the waterfall printed after each turn is gone.

<!-- BEGIN auto:diff prev=05-blocking-agent src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>05-blocking-agent/main.py</code></summary>

```diff
--- docs/teaching/05-blocking-agent/main.py
+++ docs/teaching/06-streaming-agent/main.py
@@ -1,12 +1,13 @@
-"""Chapter 5 — The blocking agent.
-
-Chapter 4's pipeline with a language model where the parrot was. It waits for
-the model's whole answer before it makes a sound, so the longer the answer, the
-longer the silence. After each turn it draws where that silence went.
-
-    uv run python docs/teaching/05-blocking-agent/main.py
-
-``gap_decomposition_probe.py`` shows the same drawing without a key or microphone.
+"""Chapter 6 — Streaming agent + sentence-boundary TTS.
+
+Chapter 5 waited for the whole reply before it spoke. This version reads the
+reply as the model writes it and hands each sentence to the voice as soon as it is
+complete, so a long answer starts playing while the model is still writing it.
+
+    uv run python docs/teaching/06-streaming-agent/main.py
+
+``overlap_probe.py --draw`` shows the overlap without a key or microphone, and
+``measure_start.py`` measures it in the bundle this script saves.

 Dependencies:
     uv sync --extra quickstart --extra deepgram --group dev
@@ -35,16 +36,19 @@
 from easycat.events import (
     EventBus,
     STTEventType,
+    TTSEventType,
     VADStartSpeaking,
     VADStopSpeaking,
 )
 from easycat.journal import InMemoryRingBuffer, JournalRecordKind
 from easycat.providers import close_if_supported
-from easycat.recipes import speak
+from easycat.session import split_at_sentence_boundaries
 from easycat.stt.factory import create_stt
+from easycat.text.markdown import strip_markdown
 from easycat.transports import LocalTransportConfig
 from easycat.transports.local import LocalTransport
 from easycat.tts.factory import create_tts
+from easycat.tts.input import TTSInput
 from easycat.vad import VADConfig
 from easycat.vad.factory import create_vad

@@ -52,7 +56,7 @@
 PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
 MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"
-SESSION_ID = f"ch05-blocking-{int(time.time())}"
+SESSION_ID = f"ch06-streaming-{int(time.time())}"


 class MiniTurnDetector:
@@ -89,76 +93,123 @@
                 self._preroll.append(chunk)


-class FirstAudioProbe:
-    """Pass audio through to the speaker and note when the first chunk went."""
-
-    def __init__(self, transport) -> None:
-        self._transport = transport
-        self.first_audio_at: float | None = None
-
-    async def send_audio(self, chunk: AudioChunk) -> bool:
-        accepted = await self._transport.send_audio(chunk)
-        normalized = accepted is None or bool(accepted)
-        if normalized and self.first_audio_at is None:
-            self.first_audio_at = time.monotonic()
-        return normalized
-
-    def pending_playout_ms(self) -> float:
-        """How much sound the speaker still has to play. ``speak`` asks before each chunk."""
-        return self._transport.pending_playout_ms()
-
-
-def span(journal: InMemoryRingBuffer, name: str, t0: float, **extra) -> None:
-    """Record how long one step took, from ``t0`` until now."""
-    elapsed_ms = (time.monotonic() - t0) * 1000
-    journal.append(
-        kind=JournalRecordKind.EVENT,
-        name=name,
-        session_id=SESSION_ID,
-        data={"stage": name.split(".")[1], "elapsed_ms": elapsed_ms, **extra},
-    )
-
-
-async def blocking_agent(client: AsyncOpenAI, user_text: str) -> str:
-    """Send the user's words, wait for the whole answer, return it."""
-    resp = await client.chat.completions.create(
+async def stream_sentences_to_tts(
+    client: AsyncOpenAI,
+    user_text: str,
+    sentence_queue: asyncio.Queue[str | None],
+    journal: InMemoryRingBuffer,
+) -> None:
+    """Read the reply as the model writes it; queue each sentence once complete."""
+    stream = await client.chat.completions.create(
         model=MODEL,
         reasoning_effort="none",
         messages=[
             {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
             {"role": "user", "content": user_text},
         ],
-    )
-    return resp.choices[0].message.content or ""
-
-
-def print_waterfall(steps: list[tuple[str, float]]) -> None:
-    """Draw where the silence went: one bar per step, each starting where the last ended."""
-    total = sum(ms for _, ms in steps) or 1.0
-    elapsed = 0.0
-    for name, ms in steps:
-        left, right = round(40 * elapsed / total), round(40 * (elapsed + ms) / total)
-        print(f"    {name:<25}{' ' * left}{'█' * (right - left):<{40 - left}} {ms:5.0f} ms")
-        elapsed += ms
-
-
-def print_missing_gap(accepted_chunks: int, rejected_chunks: int) -> None:
-    """Say why there was no first sound to time, instead of printing a made-up number."""
-    if accepted_chunks:
-        print("  (turn gap unavailable — accepted TTS audio had no timestamp)")
-    elif rejected_chunks:
-        print(f"  (turn gap unavailable — transport rejected all {rejected_chunks} TTS chunks)")
-    else:
-        print("  (turn gap unavailable — TTS produced no audio)")
+        stream=True,
+    )
+
+    buffer = ""
+    first_token_t: float | None = None
+    async for chunk in stream:
+        delta = chunk.choices[0].delta.content or ""
+        if not delta:
+            continue
+        if first_token_t is None:
+            first_token_t = time.monotonic()
+            journal.append(
+                kind=JournalRecordKind.EVENT,
+                name="agent.first_token",
+                session_id=SESSION_ID,
+                data={"stage": "agent", "t_ms": first_token_t * 1000},
+            )
+        buffer += delta
+
+        # ``ready`` holds any complete sentences at the front of the buffer.
+        # The unfinished rest stays in ``buffer`` until more text arrives.
+        ready, buffer = split_at_sentence_boundaries(buffer)
+        if ready.strip():
+            spoken = strip_markdown(ready).strip()
+            if spoken:
+                await sentence_queue.put(spoken)
+                journal.append(
+                    kind=JournalRecordKind.EVENT,
+                    name="agent.sentence",
+                    session_id=SESSION_ID,
+                    data={"stage": "agent", "text": spoken, "t_ms": time.monotonic() * 1000},
+                )
+
+    # The model may stop without a final full stop. Say what is left.
+    if buffer.strip():
+        spoken = strip_markdown(buffer).strip()
+        if spoken:
+            await sentence_queue.put(spoken)
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="agent.done",
+        session_id=SESSION_ID,
+        data={"stage": "agent", "t_ms": time.monotonic() * 1000},
+    )
+    await sentence_queue.put(None)  # tells the drain there is nothing more to say
+
+
+async def drain_sentences_to_speaker(
+    tts, transport, sentence_queue: asyncio.Queue[str | None], journal: InMemoryRingBuffer
+) -> tuple[float | None, int, int]:
+    """Synthesise one sentence at a time and pass its audio to the speaker.
+
+    ``transport.send_audio`` puts a chunk in the playback queue and returns
+    at once. So this loop finishes *making* sentence 1 long before sentence 1
+    has finished *playing*, and starts on sentence 2 in the meantime.
+    """
+    first_audio_t: float | None = None
+    accepted_chunks = rejected_chunks = 0
+    while True:
+        sentence = await sentence_queue.get()
+        if sentence is None:
+            break
+
+        synth_start = time.monotonic()
+        sentence_accepted = sentence_rejected = 0
+        async for event in tts.synthesize(TTSInput(text=sentence)):
+            if event.type == TTSEventType.AUDIO and event.audio is not None:
+                accepted = await transport.send_audio(event.audio)
+                if accepted:
+                    accepted_chunks += 1
+                    sentence_accepted += 1
+                    if first_audio_t is None:
+                        first_audio_t = time.monotonic()
+                        journal.append(
+                            kind=JournalRecordKind.EVENT,
+                            name="tts.first_audio",
+                            session_id=SESSION_ID,
+                            data={"stage": "tts", "t_ms": first_audio_t * 1000},
+                        )
+                else:
+                    rejected_chunks += 1
+                    sentence_rejected += 1
+        journal.append(
+            kind=JournalRecordKind.EVENT,
+            name="stage.tts.execute",
+            session_id=SESSION_ID,
+            data={
+                "stage": "tts",
+                "start_ms": synth_start * 1000,
+                "end_ms": time.monotonic() * 1000,
+                "elapsed_ms": (time.monotonic() - synth_start) * 1000,
+                "accepted_chunks": sentence_accepted,
+                "rejected_chunks": sentence_rejected,
+                "text": sentence,
+            },
+        )
+    return first_audio_t, accepted_chunks, rejected_chunks


 async def run_turn(
     transport, stt, client, tts, journal, estimated_speech_end_t: float | None = None
 ) -> None:
-    """Collect the transcript, ask the LLM, speak the reply. One step at a time.
-
-    ``estimated_speech_end_t`` is the detector's estimate of the user's last sound.
-    """
+    """Finish the transcript, then write and speak the reply at the same time."""
     # A turn can yield several FINAL segments; join them (as chapter 4
     # does) and stamp the gap start at the last one.
     finals: list[str] = []
@@ -173,50 +224,23 @@
     if not final_text.strip() or stt_final_t is None:
         return

+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="stt.final",
+        session_id=SESSION_ID,
+        data={"stage": "stt", "text": final_text, "t_ms": stt_final_t * 1000},
+    )
     print(f"  user: {final_text!r}")
-
-    # Step 1: our own code, between the transcript and the LLM call. Next to nothing.
-    agent_dispatch = time.monotonic()
-    span(
-        journal,
-        "stage.stt_to_agent",
-        stt_final_t,
-        at_ms=(agent_dispatch - stt_final_t) * 1000,
-    )
-
-    # Step 2: the LLM. We wait for the last token before doing anything with the first.
-    agent_start = time.monotonic()
-    reply = await blocking_agent(client, final_text)
-    agent_end = time.monotonic()
-    span(
-        journal,
-        "stage.agent.execute",
-        agent_start,
-        prompt=final_text,
-        reply=reply,
-    )
-
-    # Step 3: TTS. ``speak`` returns once the whole reply has been queued, long after
-    # the user starts to hear it, so the probe notes the first chunk on its way past.
-    tts_start = time.monotonic()
-    print(f"  bot:  {reply!r}")
-    audio_probe = FirstAudioProbe(transport)
-    accepted_chunks, rejected_chunks = await speak(audio_probe, reply, tts=tts)
-    tts_end = time.monotonic()
-    first_audio_t = audio_probe.first_audio_at
-    tts_first_audio_ms = None if first_audio_t is None else (first_audio_t - tts_start) * 1000
-    tts_enqueue_ms = (tts_end - tts_start) * 1000
-    span(
-        journal,
-        "stage.tts.execute",
-        tts_start,
-        text=reply,
-        first_audio_ms=tts_first_audio_ms,
-        enqueue_ms=tts_enqueue_ms,
-        accepted_chunks=accepted_chunks,
-        rejected_chunks=rejected_chunks,
-    )
-
+    sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
+    # Two tasks, one queue between them. If the model fails half-way, the
+    # TaskGroup also stops the drain, which would otherwise wait forever.
+    async with asyncio.TaskGroup() as tasks:
+        tasks.create_task(stream_sentences_to_tts(client, final_text, sentence_queue, journal))
+        drain = tasks.create_task(
+            drain_sentences_to_speaker(tts, transport, sentence_queue, journal)
+        )
+    first_audio_t, accepted_chunks, rejected_chunks = drain.result()
+    reply_enqueue_gap = (time.monotonic() - stt_final_t) * 1000
     total_gap = None if first_audio_t is None else (first_audio_t - stt_final_t) * 1000
     speech_end_to_stt_final = (
         None if estimated_speech_end_t is None else (stt_final_t - estimated_speech_end_t) * 1000
@@ -235,30 +259,25 @@
             "total_gap_ms": total_gap,
             "estimated_speech_end_to_first_audio_ms": v2v_gap,
             "estimated_speech_end_to_stt_final_ms": speech_end_to_stt_final,
-            "stt_to_agent_ms": (agent_dispatch - stt_final_t) * 1000,
-            "agent_ms": (agent_end - agent_start) * 1000,
-            "tts_ms": tts_first_audio_ms,
-            "tts_enqueue_ms": tts_enqueue_ms,
+            "reply_enqueue_gap_ms": reply_enqueue_gap,
             "tts_accepted_chunks": accepted_chunks,
             "tts_rejected_chunks": rejected_chunks,
-            "text": reply,
+            "text": final_text,
         },
     )
     if total_gap is None:
-        print_missing_gap(accepted_chunks, rejected_chunks)
-        return
-    if rejected_chunks:
-        print(f"  (playback queue full: {rejected_chunks} chunks of the reply were dropped)")
-    steps = [
-        ("LLM, whole answer", (agent_end - agent_dispatch) * 1000),
-        ("TTS, first sound", total_gap - (agent_end - stt_final_t) * 1000),
-    ]
-    if speech_end_to_stt_final is not None:
-        steps.insert(0, ("end silence, then STT", speech_end_to_stt_final))
-    print_waterfall(steps)
-    print(f"  (turn gap: {total_gap:.0f} ms — STT final → first audio accepted)")
-    if v2v_gap is not None:
-        print(f"  (voice-to-voice gap: {v2v_gap:.0f} ms — your last sound → first audio)")
+        if accepted_chunks:
+            print("  (turn gap unavailable — accepted TTS audio had no timestamp)")
+        elif rejected_chunks:
+            print(
+                f"  (turn gap unavailable — transport rejected all {rejected_chunks} TTS chunks)"
+            )
+        else:
+            print("  (turn gap unavailable — TTS produced no audio)")
+    else:
+        print(f"  (turn gap: {total_gap:.0f} ms — STT final → first audio accepted)")
+        if v2v_gap is not None:
+            print(f"  (voice-to-voice gap: {v2v_gap:.0f} ms — your last sound → first audio)")


 async def collect_turns(transport, detector, stt_factory, client, tts, journal) -> None:
@@ -332,7 +351,7 @@
             tts = create_tts("openai")
             resources.push_async_callback(close_if_supported, tts)

-            print("Ask something that needs a long answer. Count the silence.\n")
+            print("Ask for something that takes a few sentences. Ctrl-C to stop.\n")
             try:
                 await collect_turns(transport, detector, stt_factory, client, tts, journal)
             except (KeyboardInterrupt, asyncio.CancelledError):
```

</details>
<!-- END auto:diff -->
