# Chapter 9 — Interruption / Barge-in

<!-- BEGIN auto:navigation -->
**Progress: 10 of 16** · [← Chapter 8 — Smart-turn](../08-smart-turn/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 10 — Cleaning the Signal →](../10-cleaning-signal/)
<!-- END auto:navigation -->

> The bot is halfway through a long answer and you have heard enough. Make it stop, keep the words
> you said to stop it, and make sure it knows how far it got.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 7 — Tools, Mid-stream (optional, one minute)</summary>

Answer from memory, then run the check:

A tool takes 50, 500, 1,500 or 4,000 ms, and the bot says `Let me check.` if it has waited 300
ms. In which cases does the answer itself come sooner? When is the user still left in silence
for seconds?

```bash
uv run python docs/teaching/07-tools/tool_timeline_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## A bot that cannot be interrupted

Ask the bot from any earlier chapter how to make tomato soup. It tells you to fry an onion, and you
want to know what comes after the onion. You say "sorry, what came after the onion?" and the bot
carries on, through the garlic, the tomatoes, the stock and the cream. It never heard you. Its
program reads the microphone, then speaks, then reads the microphone again, and right now it is
speaking.

A conversation where only one side can be heard at a time, as on a walkie-talkie, is called
*half duplex*. A phone call is *full duplex*: both sides can talk and listen at once. People rely on
that. When you cut in on a friend, they stop within a word or two, and because they know which step
they had reached, "what came after that?" makes sense to them.

Speaking over the bot is called **barge-in**. To deal with it as well as your friend does, the bot
has to do four things:

1. notice that you are speaking,
2. go quiet at once,
3. keep the words you interrupted it with,
4. know how much of its answer you had heard.

This chapter adds them in three versions of one program.

## Prerequisites

- [Chapter 8](../08-smart-turn/), and [chapter 4](../04-vad-preroll/) for the detector used here.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Check them with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if they live in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below. If a program is to read the result,
  use `uv run easycat doctor --env-file .env --json`.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.

No microphone or keys? The two probes below show everything that matters in this chapter.

## Run it

Wear headphones. On speakers the bot hears its own voice and takes it for yours, and this chapter
makes it react to that.

Ask each version "How do I make tomato soup?". After the first sentence, cut in with "Sorry, what
came after the onion?".

```bash
uv run python docs/teaching/09-interruption/ignore.py
uv run python docs/teaching/09-interruption/cancel.py
uv run python docs/teaching/09-interruption/estimate.py
```

| Script | What happens when you cut in |
|---|---|
| A, `ignore.py` | It notices you, prints a line, and reads out the whole recipe. Your question is lost. |
| B, `cancel.py` | It stops. But it believes that it told you everything, down to the cream. |
| C, `estimate.py` | It stops, and it knows that it had only got to the onion. |

All three print a line that starts with `history, bot`. It shows what the bot will remember having
said. Compare that line in B and C.

`uv run python docs/teaching/09-interruption/main.py` runs C, the finished version.

## Listening while talking

In chapter 8, speaking a reply was a step in the loop, so the loop could not hear anything until the
reply was over. Version A starts the reply as a background task instead:

```python
reply = asyncio.create_task(speak())  # the answer runs on its own
...
tag, chunk = await mic_queue.get()  # and we are listening again at once
```

Two tasks now run for the whole call, and a third exists while the bot talks:

```text
microphone --> detector --> mic_queue --> coordinator --> speech to text
                                               |
                                               | starts, and later stops
                                               v
                                          reply task: model --> voice --> speaker queue
```

The detector keeps running while the bot speaks, and it reports your speech like any other. Version
A writes `user.barge_in.ignored` to the journal and does nothing else.

## What is there to stop?

It is tempting to think of stopping as telling the model to stop writing. Look at where things stand
four seconds into the answer:

```text
written by the model    all six sentences, finished a while ago
turned into sound       the first 6 seconds
waiting to be played    2 of those seconds
played                  4 seconds
```

The model finished long ago, and cancelling it changes nothing. The voice also works much faster
than you can listen, so there is always sound in stock. If you stop only the model and the voice,
the bot talks on for as long as that stock lasts. It has to be thrown away.

How big the stock gets is up to you. If a 30-second answer were sent at full speed, most of it would
be waiting in the transport after a few seconds. `LocalTransport` keeps ten seconds and drops the
rest, so the answer would even lose its end. `wait_for_room` therefore holds the next piece back
while more than two seconds are waiting.

Version B stops the reply in this order:

```python
reply.token.cancel()  # 1. nothing new gets into the queue
await transport.clear_audio()  # 2. what is in the queue is thrown away: silence
await observe_bot_task(reply.task, journal)  # 3. now wait for the reply task to finish
```

The order matters. If the queue were cleared first, the voice could slip one more piece into it, and
you would hear a stray syllable. If the program waited for the task first, you would have to listen
until some slow network request had ended.

The token is a flag. The reply task looks at it before every step and gives up when it is set. That
is *cooperative* cancellation: nobody is stopped in the middle of something, but a task that waits
for the network only sees the flag when the network answers.

On a phone line the queue is not in your program at all. Your audio waits at the phone company, and
emptying your own queue leaves the caller listening. Twilio has a
[`clear` message](https://www.twilio.com/docs/voice/media-streams/websocket-messages) for this. The
caller hears the bot until that message has arrived, so the network adds a delay of its own.

## How fast can it react?

```text
you start to speak ---- 250 ms ----> the VAD is sure -- about 1 ms --> the queue is empty
```

The journal record `interruption.cancel_complete` holds the second number, measured in your own run.
It hardly matters. Almost all of the delay is `min_speech_duration_ms` from chapter 4, the 250 ms of
speech that the VAD wants before it believes you. (Silero looks at 32 ms at a time, so in practice
it takes 288 ms.)

You could ask for 100 ms. The bot would feel more alert, and it would also stop for a cough.

## Not every sound is an interruption

While you listen to someone you say "mm-hm" and "right". You are asking them to go on. These sounds
are called *backchannels*, and they are common: in one study of phone calls, [73% of the overlaps
that were looked at involved one](https://pmc.ncbi.nlm.nih.gov/articles/PMC4464110/). To a VAD,
"mm-hm" and "stop" are both speech. The program here stops for either, then sends "mm-hm" to the
model as your next question.

There are several defences, and each has a price:

| Defence | Price |
|---|---|
| Wait for more speech. [LiveKit's default](https://docs.livekit.io/reference/agents/turn-handling-options/) is 0.5 s. | Real interruptions take longer to work. |
| Wait until STT has recognised a word. | The same, plus the time STT needs. |
| Stop at once, and resume if no words follow. LiveKit waits 2 s for them. | The bot stutters when you cough. |
| Use a model that tells a backchannel from a real interruption. | One more model to run, and it can be wrong. |

Short answers help as well, because there is less to interrupt.

## Keep the words that interrupted

The event `speech_started` now has two jobs. It ends the old reply, and it begins your next turn. A
handler that stops the bot and considers the event dealt with loses your question: no STT stream is
opened, and the frames that follow have nowhere to go.

That is why `route_barge_in` returns two values. The reply is gone (`None`), and the event was not
consumed (`False`), so the coordinator carries on with it as usual and opens a stream for your turn.
The 460 ms of pre-roll from chapter 4 go in first. They contain your "Sorry", which was said before
the VAD was sure.

## What does the bot think it said?

A model remembers nothing between requests. Each request carries the conversation so far, and until
now these scripts sent only your last sentence. From here on they keep a `history` list and send all
of it.

That raises a question a text chat never has: after an interruption, what should the history say the
bot said? Version B stores what the model wrote. This probe runs the real B and C with a scripted
user and a pretend voice, and prints what the model is told when you ask your second question:

```bash
uv run python docs/teaching/09-interruption/next_turn_probe.py
```

```text
cancel.py: the second request says
  user       How do I make tomato soup?
  assistant  Start by frying one chopped onion gently in butter until it turns soft. Add two
             cloves of garlic and stir for about a minute. Then pour in two cans of tomatoes and a
             cup of stock. Let it simmer for twenty minutes with the lid half on. Blend it until
             it is smooth and taste it for salt. A spoon of cream at the end makes it milder.
  user       Sorry, what came after the onion?

estimate.py: the second request says
  user       How do I make tomato soup?
  assistant  Start by frying one chopped onion gently in butter...
  user       Sorry, what came after the onion?
```

In B the model reads that it has already explained the whole recipe. It may answer "as I said, the
garlic", or ask whether you got the part about the cream. You heard neither. In C it knows that you
only got the first step. The three dots tell it that it was cut off.

## Written, sent, heard

So C needs to know which words you heard. There are three amounts to choose from:

- **written**: everything the model produced,
- **sent**: everything the transport accepted,
- **heard**: everything that has left the speaker.

"Sent" looks like the honest choice, because `send_audio` returns `True` for it. Try it with
numbers.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** A model writes a recipe of six sentences. The voice makes sound five times faster
> than it plays, and the program holds back while two seconds are waiting. You interrupt after
> four seconds of sound. How much was written, how much was sent, and how much did you hear?
>
> ```bash
> uv run python docs/teaching/09-interruption/heard_probe.py
> ```
>
> **Look for:** all six sentences were written and six seconds of sound were sent, but the
> speaker stopped inside the first sentence, and the estimate names the same last word.
>
> **Then explain:** Say what goes wrong in the next turn if the history keeps the written text,
> and what still goes wrong if it keeps the sent text.
<!-- END auto:offline-checkpoint -->

Shortened, the output is:

```text
sound_played_s   4.0
sound_waiting_s  2.0
text_written     (all six sentences)
text_sent        Start by frying one chopped onion gently in butter until it turns soft. Add two
text_heard       Start by frying one chopped onion gently in butter
estimate         Start by frying one chopped onion gently in butter
```

A history built from "sent" claims that the bot had already started on the garlic. The gap is always
the sound that is waiting, here two seconds or six words. The longer the queue may grow, the further
"sent" runs ahead.

The estimate gets it right with a subtraction and a division:

```text
sent 6.0 s  -  waiting 2.0 s  =  played 4.0 s
the first sentence is 71 characters long and takes 5.5 s
4.0 / 5.5 = 73%, and 73% of 71 characters is 52
character 52 is inside "until", so go back to the end of "butter"
```

In code, with one entry per sentence:

<!-- BEGIN auto:snippet src=estimate.py symbol=TurnLedger -->
```python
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
```
<!-- END auto:snippet -->

It goes sentence by sentence for a reason. Once a sentence has been synthesised, its length in
seconds is known exactly, however slowly this voice speaks. Only inside the sentence you interrupted
does the code assume an even pace, so it can be off by a word there, and that error is not carried
into the next sentence.

If you interrupt while a sentence is still being synthesised, nobody knows its length yet. For that
case `full_size` guesses 15 characters per second. And `route_barge_in` reads the length of the
queue before it empties it, because afterwards the number is gone.

"Heard" here means "left our queue". A Bluetooth headset may still be holding a little of it, and
nobody knows whether you were paying attention. For the model's memory it is close enough.

## How EasyCat does it

| In this chapter | In EasyCat | What the difference prevents |
|---|---|---|
| `route_barge_in` | `TurnManager._handle_barge_in` in `session/turn_manager.py`, then `TurnCancellation.begin_barge_in` in `session/_cancellation.py` | The same order: sound off, then your new turn with its pre-roll. The tidying up happens in the background, so a slow provider cannot hold up your next question. |
| A flag that the reply checks | The flag (`CancelToken`), and the turn's task is cancelled as well | A reply that waits for the network would not see the flag. |
| Empty one queue | Empty EasyCat's own outbound queue, then call `transport.clear_audio()` | On a phone or in a browser the sound is waiting at the other end. Twilio gets its `clear` message here. |
| `wait_for_room`, with two seconds | The same with five seconds, for transports that keep a queue on this side. The rest waits in EasyCat's own queue. | A long answer would overflow the transport and lose its end. |
| `TurnLedger` | `session/interruption.py`. It judges the length of an unfinished sentence by the finished ones in the same reply, and guesses 15 characters per second only if there are none. | With a slow voice, the guess would be wrong in every sentence. |
| `history.append(...)` | `apply_interruption(...)` on the agent bridge | The history belongs to your agent framework, and each bridge knows how to shorten the last message there. |

### How does it know that you have heard it all?

A ten-second answer may be made and sent within two seconds:

```text
seconds   0    1    2    3    4    5    6    7    8    9    10
voice     ##########
speaker   ##################################################
                    ^ nothing left to make        ^ "stop!"
```

Suppose EasyCat called the reply finished as soon as there was nothing left to make. Your "stop!"
would then be the beginning of an ordinary new turn. Nobody would empty the queue, and the bot would
talk over you for two more seconds. So the session stays in the state `BOT_SPEAKING` until you should
have heard the last word, and speech before that moment is a barge-in.

`wait_for_playout` does the same job in this chapter's scripts, and there it is easy. The queue is in
the same program, so `pending_playout_ms()` can look at it. In a real call the sound is often waiting
somewhere else:

| Where the sound is waiting | How EasyCat knows how much is left |
|---|---|
| on this side, in `LocalTransport` or WebRTC | it asks, with the same `pending_playout_ms()` |
| in a browser behind a WebSocket or WebTransport | it calculates |
| at Twilio or Telnyx | it calculates, and the phone company confirms |

A clock is enough for the calculation, because one second of sound always takes one second to play.
EasyCat remembers a single moment, `ends_at`, when everything it has sent so far will have been
played. Every new piece makes that moment later by its own length:

```python
ends_at = max(ends_at, now) + length_of_piece
```

The `max` is for a queue that has run dry. The next piece then starts to play now, and not in the
past. In the picture, `ends_at` stands at 10 seconds when the last piece goes out at 2, so EasyCat has
eight seconds to wait.

The clock leaves out the time that the sound needs to cross the network, so it is a little early. A
phone company can do better. Twilio lets a program send a *mark* behind the audio, and returns it
when playback has got that far. When EasyCat works out what you heard, a returned mark counts for more
than its own clock. And before it hangs up, it gives the last mark up to half a second to come back, so
that nobody hears "Good" without the "bye".

When the wait is over, the session emits `BotStoppedSpeaking`. A reply that you interrupt gets an
`Interruption` event instead, and what you had heard by then is worked out from the same bookkeeping.
You can read it in the journal record `assistant_interruption_notified`, under `text_spoken`.

To watch a real session do all this, run `uv run python docs/teaching/one_turn.py`. In the first
exchange, `BotStoppedSpeaking` comes about 800 ms after the agent has written its last word. The second
one is a barge-in.

### Before you rely on it

- **250 ms of any speech is an interruption**, also while the bot is still thinking. There is no
  backchannel filter and no resuming. The one exception is a queued session action with
  `no_interrupt=True`, which is the default for ending or transferring a call. While it waits to run,
  speaking does not stop the bot.
- **It takes a VAD to notice you.** If your STT service ends the turns itself, EasyCat runs one for
  this purpose only. If none is installed, it logs a warning and the bot cannot be interrupted.
- **The heard text is an estimate.** Like the ledger, it can be off by a word or two inside the
  sentence that you cut short.
- **Tools are cancelled too.** An async tool stops at its next `await`, so a payment can stop
  halfway. Make such a tool safe to run twice, or protect the critical part with `asyncio.shield`.

[Conversation controls](../../using-easycat/03-conversation-controls/) covers the settings.

## Try breaking it

1. Without a microphone: run `heard_probe.py` with `--at 0.5` and with `--at 9`. How many words too
   many does `text_sent` count each time, and why is it about the same number?
2. In `cancel.py`, comment out `await transport.clear_audio()` and interrupt. Count how long the bot
   keeps talking, and compare that with `MAX_QUEUED_MS`.
3. Say "mm-hm" during an answer from `estimate.py`. Read the next `user:` line, and listen to what
   the bot makes of it.
4. Turn the volume down, take the headphones off, and ask for the recipe once more. The bot
   interrupts itself.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

The last experiment is the subject of [chapter 10](../10-cleaning-signal/). The bot now stops for
any speech it hears, and through a loudspeaker the first speech it hears is its own.

## What changed in the code

Compared with chapter 8's `main.py`:

- The reply runs as a background task, and microphone events pass through `mic_queue`.
- The detector is chapter 4's again. Smart-turn would work here too; leaving it out keeps the
  scripts short.
- `history` holds the conversation and is sent with every request.
- `wait_for_room` keeps at most two seconds of audio waiting, and `wait_for_playout` keeps the reply
  alive until the speaker is quiet.

From A to B, a `CancelToken` and `route_barge_in` arrive. From B to C, the ledger arrives, and the
history gets the heard text:

<!-- BEGIN auto:diff prev=09-interruption prev_src=cancel.py src=estimate.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>09-interruption/cancel.py</code></summary>

```diff
--- docs/teaching/09-interruption/cancel.py
+++ docs/teaching/09-interruption/estimate.py
@@ -1,16 +1,12 @@
-"""Chapter 9b: stop when the user speaks.
-
-    uv run python docs/teaching/09-interruption/cancel.py
-
-Same program as ``ignore.py`` plus a ``CancelToken`` for each reply. When you
-start speaking while the bot talks, three things stop, in this order:
-
-- the speaker: audio that is queued but not yet played is thrown away;
-- the voice: no further audio is synthesised or sent;
-- the agent: no further text is read from the model.
-
-One mistake is left in on purpose. The history still gets everything the model
-wrote, including the part you talked over. ``estimate.py`` fixes that.
+"""Chapter 9c: stop when the user speaks, and remember only what they heard.
+
+    uv run python docs/teaching/09-interruption/estimate.py
+
+``cancel.py`` stops the sound but leaves the model believing it said its whole
+reply. This version keeps a ledger while it speaks: which sentence each piece of
+audio belongs to, and how much of that audio the transport took. When you
+interrupt, it subtracts the audio that was still waiting to play and writes only
+the words before that point into the conversation history.

 Dependencies:
     uv sync --extra quickstart --extra deepgram --group dev
@@ -30,7 +26,7 @@
 import time
 import types
 from contextlib import AsyncExitStack
-from dataclasses import dataclass
+from dataclasses import dataclass, field
 from pathlib import Path

 from openai import AsyncOpenAI
@@ -65,11 +61,68 @@
 END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
 PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
 RUNS_DIR = Path(__file__).parent / "runs"
-SESSION_ID = f"ch09b-cancel-{int(time.time())}"
+SESSION_ID = f"ch09c-estimate-{int(time.time())}"

 MAX_QUEUED_MS = 2_000  # stop sending while this much audio is waiting to play
 PLAYOUT_POLL_S = 0.02
 PLAYOUT_MARGIN_S = 0.5
+
+BYTES_PER_SECOND = 24_000 * 2  # PCM16 mono at 24 kHz
+CHARS_PER_SECOND = 15  # a guess, used only while a sentence is still being synthesized
+
+
+# ── What did the user hear? ───────────────────────────────────────
+
+
+def cut_at_word(text: str, share: float) -> str:
+    """The first ``share`` of a sentence, without half a word at the end."""
+    cut = int(len(text) * share)
+    if text[cut : cut + 1].strip():  # mid-word: go back to the last space
+        cut = text.rfind(" ", 0, cut) + 1
+    return text[:cut].strip()
+
+
+@dataclass
+class SpokenSentence:
+    text: str
+    audio_bytes: int = 0  # audio the transport has taken so far
+    finished: bool = False  # True once TTS has made all of it
+
+    def full_size(self) -> int:
+        """Bytes the whole sentence takes. Exact when finished, else a guess."""
+        if self.finished:
+            return self.audio_bytes
+        guess = len(self.text) * BYTES_PER_SECOND // CHARS_PER_SECOND
+        return max(self.audio_bytes, guess)
+
+
+@dataclass
+class TurnLedger:
+    """What one reply sent to the speaker, sentence by sentence."""
+
+    sentences: list[SpokenSentence] = field(default_factory=list)
+
+    def start_sentence(self, text: str) -> SpokenSentence:
+        self.sentences.append(SpokenSentence(text))
+        return self.sentences[-1]
+
+    @property
+    def bytes_accepted(self) -> int:
+        return sum(sentence.audio_bytes for sentence in self.sentences)
+
+    def heard_text(self, unplayed_bytes: int = 0) -> str:
+        """The words that had left the speaker, given the audio still queued."""
+        played = self.bytes_accepted - unplayed_bytes
+        heard: list[str] = []
+        for sentence in self.sentences:
+            if played <= 0:
+                break
+            if not sentence.audio_bytes:
+                continue
+            share = min(1.0, played / sentence.full_size())
+            heard.append(cut_at_word(sentence.text, share))
+            played -= sentence.full_size()
+        return " ".join(part for part in heard if part)


 # ── Listening ─────────────────────────────────────────────────────
@@ -131,22 +184,21 @@
 # ── Speaking ──────────────────────────────────────────────────────


-async def run_agent(client, messages, sentence_queue, cancel: CancelToken) -> str:
-    """Stream the reply, pass it on one sentence at a time, return all of it."""
+async def run_agent(client, messages, sentence_queue, cancel: CancelToken) -> None:
+    """Stream the reply and pass it on one sentence at a time."""
     stream = await client.chat.completions.create(
         model=MODEL,
         reasoning_effort="none",
         messages=messages,
         stream=True,
     )
-    written = buffer = ""
+    buffer = ""
     async for chunk in stream:
         if cancel.is_cancelled:
             break
         delta = chunk.choices[0].delta.content or ""
         if not delta:
             continue
-        written += delta
         buffer += delta
         ready, buffer = split_at_sentence_boundaries(buffer)
         if ready.strip():
@@ -158,7 +210,6 @@
         if spoken:
             await sentence_queue.put(spoken)
     await sentence_queue.put(None)
-    return written


 async def wait_for_room(transport, cancel: CancelToken) -> None:
@@ -173,20 +224,22 @@
         queued_ms = transport.pending_playout_ms()


-async def drain_to_speaker(tts, transport, sentence_queue, cancel, journal) -> None:
-    """Synthesise sentence by sentence, checking for a cancel before every piece."""
+async def drain_to_speaker(tts, transport, sentence_queue, cancel, ledger, journal) -> None:
+    """Synthesise sentence by sentence and note how much audio each one got."""
     while True:
         text = await sentence_queue.get()
         if text is None or cancel.is_cancelled:
             break
+        sentence = ledger.start_sentence(text)
         async for event in tts.synthesize(TTSInput(text=text)):
             if cancel.is_cancelled:
                 await tts.cancel()
                 break
             if event.type == TTSEventType.AUDIO and event.audio is not None:
                 await wait_for_room(transport, cancel)
-                if not cancel.is_cancelled:
-                    await transport.send_audio(event.audio)
+                if not cancel.is_cancelled and await transport.send_audio(event.audio):
+                    sentence.audio_bytes += len(event.audio.data)
+        sentence.finished = not cancel.is_cancelled
         journal.append(
             kind=JournalRecordKind.EVENT,
             name="stage.tts.execute",
@@ -194,6 +247,7 @@
             data={
                 "stage": "tts",
                 "text": text,
+                "bytes_accepted_so_far": ledger.bytes_accepted,
                 "cancelled": cancel.is_cancelled,
             },
         )
@@ -220,23 +274,26 @@

     task: asyncio.Task
     token: CancelToken
+    ledger: TurnLedger


 def start_reply(client, tts, transport, journal, history) -> Reply:
     """Start answering without waiting for it, so the coordinator keeps listening."""
     cancel = CancelToken()
+    ledger = TurnLedger()

     async def speak() -> None:
         sentences: asyncio.Queue = asyncio.Queue()
         async with asyncio.TaskGroup() as tasks:
-            agent = tasks.create_task(run_agent(client, list(history), sentences, cancel))
-            tasks.create_task(drain_to_speaker(tts, transport, sentences, cancel, journal))
+            tasks.create_task(run_agent(client, list(history), sentences, cancel))
+            tasks.create_task(drain_to_speaker(tts, transport, sentences, cancel, ledger, journal))
         await wait_for_playout(transport, cancel)
-        # Interrupted or not, the history gets everything the model wrote.
-        history.append({"role": "assistant", "content": agent.result()})
-        print(f"  history, bot: {agent.result()!r}")
-
-    return Reply(asyncio.create_task(speak()), cancel)
+        if not cancel.is_cancelled:
+            said = ledger.heard_text()  # nothing left in the queue: all of it
+            history.append({"role": "assistant", "content": said})
+            print(f"  history, bot: {said!r}")
+
+    return Reply(asyncio.create_task(speak()), cancel, ledger)


 async def observe_bot_task(bot_task: asyncio.Task, journal) -> None:
@@ -255,7 +312,7 @@
 # ── Interrupting ──────────────────────────────────────────────────


-async def route_barge_in(tag, reply: Reply | None, transport, journal):
+async def route_barge_in(tag, reply: Reply | None, transport, journal, history):
     """Stop a running reply when the user speaks. Returns ``(reply, consumed)``."""
     if reply is None:
         return None, False
@@ -273,6 +330,9 @@
         data={"stage": "vad", "t_ms": started_at * 1000},
     )
     reply.token.cancel()
+    # Read the queue before emptying it: this is the part nobody will hear.
+    unplayed_bytes = int(transport.pending_playout_ms() * BYTES_PER_SECOND / 1000)
+    heard = reply.ledger.heard_text(unplayed_bytes)
     await transport.clear_audio()
     clear_returned_at = time.monotonic()

@@ -290,6 +350,21 @@
             "t_ms": bot_returned_at * 1000,
         },
     )
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="interruption.estimate",
+        session_id=SESSION_ID,
+        data={
+            "stage": "interruption",
+            "full_text": " ".join(sentence.text for sentence in reply.ledger.sentences),
+            "heard_text": heard,
+            "bytes_accepted": reply.ledger.bytes_accepted,
+            "bytes_unplayed": unplayed_bytes,
+        },
+    )
+    if heard:
+        history.append({"role": "assistant", "content": f"{heard}..."})
+    print(f"  history, bot (interrupted): {heard!r}")
     # Not consumed: this speech_started also opens the user's next turn.
     return None, False

@@ -319,7 +394,7 @@
         while True:
             tag, chunk = await mic_queue.get()

-            reply, consumed = await route_barge_in(tag, reply, transport, journal)
+            reply, consumed = await route_barge_in(tag, reply, transport, journal, history)
             if consumed:
                 continue

@@ -375,7 +450,7 @@
             tts = create_tts("openai")
             resources.push_async_callback(close_if_supported, tts)

-            print("Stops when you speak. Interrupt freely. Ctrl-C to stop.\n")
+            print("Stops when you speak, and remembers what you heard. Ctrl-C to stop.\n")

             mic_queue: asyncio.Queue = asyncio.Queue()
             try:
```

</details>
<!-- END auto:diff -->
