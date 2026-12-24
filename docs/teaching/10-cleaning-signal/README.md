# Chapter 10 — Cleaning the Signal

<!-- BEGIN auto:navigation -->
**Progress: 11 of 16** · [← Chapter 9 — Interruption / Barge-in](../09-interruption/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 11 — The Journal as Mental Model →](../11-journal/)
<!-- END auto:navigation -->

> Take the headphones off. The bot now hears itself and interrupts itself. You know exactly what it
> just played, and that is enough to take its voice back out of the microphone.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 8 — Smart-turn (optional, one minute)</summary>

Answer from memory, then run the check:

Twelve pauses are judged by silence alone (200, 500 and 800 ms) and by smart-turn. Which
silence length avoids both cutting people off and making them wait? How long does smart-turn
take when it says done, and when it says not done?

```bash
uv run python docs/teaching/08-smart-turn/endpoint_wait_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## The bot interrupts itself

Run chapter 9 through a loudspeaker and ask for the soup recipe. The bot says "Start by frying one",
and stops. Nobody spoke. Its own voice left the loudspeaker, crossed the room and came back in
through the microphone. The VAD heard speech, as it should, and speech during a reply means that the
user wants to interrupt.

```text
        bot's voice ---> loudspeaker
             ^                |
             |                |  30 ms later and quieter
       the bot stops,         v
       then answers      microphone <--- your voice, also in here
       "start by              |
        frying one"           v
             ^              VAD: "someone is speaking"
             |                |
             +----------------+
```

Then it gets worse. The words that interrupted the reply count as your next turn, so STT writes down
"start by frying one" and the model receives it as something you said. The bot answers itself.

The bot's voice in the microphone is called **echo**. Headphones cut the loop, which is why every
chapter so far has asked for them. You could also switch the microphone off while the bot talks, but
then you are back at chapter 8, with a bot that cannot be interrupted. This chapter removes the
bot's voice from the microphone signal and leaves yours in. That is called **acoustic echo
cancellation**, or AEC, and it is what the `--aec` option below turns on and off.

## Prerequisites

- [Chapter 9](../09-interruption/), because the program here is chapter 9's with cleaning added.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY` for the live version. Check them with
  `uv run easycat doctor`, or `uv run easycat doctor --env-file .env` if they live in `.env`; in
  that case also add `--env-file .env` after `uv run` in the commands below. If a program is to read
  the result, use `uv run easycat doctor --env-file .env --json`.
- Live runs may incur charges and send your audio and transcripts to those providers: review your
  billing and usage limits and their provider data-handling policies, and use non-sensitive test
  content.
- Only for noise reduction (`--nr on`): `uv sync --extra quickstart --extra rnnoise --group dev`.
  Add `--extra deepgram` as well for live runs, since `uv sync` removes every extra you do not name.

## Run it

Start with the recording, which needs no microphone and no keys. It is eight seconds long. A bot
reads the soup recipe through a loudspeaker, and after 4.5 seconds a user says "Sorry, stop there.
What came after the onion?". There are two files: what the microphone heard, and what the speaker
played. The voices are synthetic and the room is simulated. If you want another room, change it in
`generate_fixtures.py` and build the files again with
`uv run python docs/teaching/10-cleaning-signal/generate_fixtures.py`.

```bash
uv run python docs/teaching/10-cleaning-signal/replay.py \
  --mic docs/teaching/10-cleaning-signal/recordings/speakerphone_loop.mic.wav \
  --ref docs/teaching/10-cleaning-signal/recordings/speakerphone_loop.ref.wav \
  --aec off
```

Then again with `--aec on`. Put side by side, the two runs print this (loudness in dBFS, as in
chapter 0):

| Second | Who is speaking | Microphone | With `--aec on` |
|---|---|---|---|
| 1 | bot | -41 | -68 |
| 2 | bot | -33 | -67 |
| 3 | bot | -36 | -68 |
| 4 | bot | -37 | -68 |
| 5 | bot, then both | -28 | -30 |
| 6 | both | -27 | -30 |
| 7 | both | -25 | -26 |
| 8 | end of both | -29 | -33 |
| **VAD hears someone at** | | **0.96 s** | **4.88 s** |

Without cancellation the VAD fires at 0.96 s, for the bot. With it, the bot's voice all but
disappears, yours stays, and the VAD waits for you.

Now live. Turn the volume low, take the headphones off, and ask "How do I make tomato soup?":

```bash
uv run python docs/teaching/10-cleaning-signal/main.py --aec off
uv run python docs/teaching/10-cleaning-signal/main.py
```

The first run should cut itself off within a sentence or two. In the second, let the bot finish
once, then ask again and interrupt it. If the second run also cuts itself off, turn the volume down
a little more.

## Why you cannot just subtract

You know what the bot played: the program sent it. The copy of that audio is called the **reference
signal**. The obvious idea is to subtract it from the microphone signal, and it does not work. The
sound that comes back has changed on the way.

Think of a single click, played at level 1000. In our recording the microphone gets:

```text
  0 ms    0      the click is still on its way
 30 ms    120    the direct sound: later, and about an eighth as large
 31 ms    ...    then a tail of small reflections from walls and table,
100 ms    0      fading to nothing
```

The air accounts for little of those 30 ms, because sound needs only 3 ms for a metre. The rest
stands for the time that audio waits inside the sound hardware before it is played and after it is
recorded. The canceller sees one delay and does not care where it comes from.

Speech is a long row of such clicks, one for every sample, and each one leaves its own tail. The
microphone hears the sum. So what has to be subtracted is the reference after the room has done this
to it. The program needs the room's list of numbers, one number per delay: how much of a sound comes
back that much later.

Nobody can type that list in. It depends on the room, the furniture, the volume and where the laptop
stands, and it changes when someone moves.

## Learning the room

The trick is to begin with a list of zeros and correct it all the time:

1. **Guess.** Take what the speaker played in the last 64 ms, multiply it by the list, and add it
   up. That is the echo you expect right now.
2. **Subtract** the guess from the microphone sample.
3. **Look at what is left.** If only the bot is talking and the list is right, nothing is left. If
   something is left, the list was wrong.
4. **Correct** every number in the list a little, in the direction that would have made the rest
   smaller. Then take the next sample.

A list that corrects itself like this is an **adaptive filter**. This is a complete one:

<!-- BEGIN auto:snippet src=echo_canceller_probe.py symbol=cancel_echo -->
```python
def cancel_echo(mic, reference, stop_learning_at=None):
    """Return the cleaned microphone signal and what was learned about the room."""
    taps = RATE * FILTER_MS // 1000
    weights = np.zeros(taps)  # weights[k]: how loudly a sound comes back k samples later
    padded = np.concatenate([np.zeros(taps - 1), reference])
    cleaned = np.zeros(len(mic))
    for n in range(len(mic)):
        recent = padded[n : n + taps][::-1]  # the last 64 ms played, newest first
        echo_guess = weights @ recent
        mistake = mic[n] - echo_guess
        cleaned[n] = mistake  # what the reference cannot explain is passed on
        if stop_learning_at is None or n < stop_learning_at:
            weights += STEP * mistake * recent / (recent @ recent + TOO_QUIET)
    return cleaned, weights
```
<!-- END auto:snippet -->

The last line of the loop is the correction. Each number changes in proportion to what was being
played at that delay, because a delay at which nothing was playing cannot be to blame. The division
makes loud and quiet passages count alike. (Textbooks call this method NLMS, *normalised least mean
squares*.)

The filter corrects itself 8,000 times a second, and each time only slightly, because a single
sample could mislead it. The first moments of the bot's voice are therefore the hardest: the list is
still empty. People who run voice agents see the same thing: echo leaks through most often
[at the start of the bot's speech](https://voiceaiandvoiceagents.com/).

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** An echo canceller is told what the speaker plays, and has to find out by itself
> that the sound comes back 30 ms later. How long does it need? What if it is told 20 ms too
> early, or half a second too early?
>
> ```bash
> uv run python docs/teaching/10-cleaning-signal/echo_canceller_probe.py
> ```
>
> **Look for:** after the first second about 17 dB or more of the echo is gone; 20 ms early still
> works, and the canceller learns 50 ms instead of 30; half a second early removes almost
> nothing.
>
> **Then explain:** Say why 20 ms does no harm and half a second does, although the canceller is
> not told about either.
<!-- END auto:offline-checkpoint -->

The first three results are these. A removal of 20 dB means that a tenth of the echo's size is left,
and 0 dB means that nothing was removed.

| The canceller is told what was played | Echo removed in seconds 1 to 8, in dB | Delay it learned |
|---|---|---|
| on time | 9, 18, 18, 18, 17, 19, 19, 25 | 30 ms |
| 20 ms too early | 8, 17, 16, 17, 15, 17, 16, 22 | 50 ms |
| 500 ms too early | 2, 4, 1, 1, 1, 2, 2, 0 | 58 ms |

In the first row it has found out by itself that the echo is 30 ms late. In the second it learned
50: those 30 and the 20 ms that the reference came too early. It cannot tell the two apart and does
not need to. In the last row the echo arrives 530 ms after its reference, but the filter only looks
back 64 ms. The 58 is a number like any other, learned from nothing.

You could give the filter a longer memory. Then there are more numbers to learn from the same sound,
and it learns more slowly. The manual of the Speex canceller suggests [about a third of the time the
room takes to go quiet](https://www.speex.org/docs/manual/speex-manual/node7.html), which for a
small room comes to roughly 100 ms.

## Tell it what was played, when it was played

The last row of that table looks like an odd mistake, but it is an easy one to make. All of the
bot's audio passes through `send_audio`, so why not hand it to the canceller there?

```python
async def send_audio(self, chunk):
    accepted = await super().send_audio(chunk)
    if accepted:
        self._just_sent.append(chunk)  # the canceller is told "this was played"
```

You know from chapter 9 why not. Sent audio is not played audio. Up to two seconds are waiting in
the queue, so the canceller hears of a sound two seconds before its echo can exist. By the time the
echo comes in, the filter has long stopped looking for it.

`wrong_order.py` runs the whole bot with this mistake. Echo cancellation reports that it is on, and
the bot interrupts itself anyway:

```bash
uv run python docs/teaching/10-cleaning-signal/wrong_order.py --mode early-reference
uv run python docs/teaching/10-cleaning-signal/wrong_order.py --mode no-reference
```

The second mode forgets the reference completely. Expect both to behave like `--aec off`. Neither
prints an error.

You can make the same mistake with the recording by adding `--ref-early-ms` to the replay command:

| Reference | Echo removed in seconds 1 to 4, in dB | VAD hears someone at |
|---|---|---|
| on time | 27, 34, 32, 30 | 4.88 s, the user |
| 1,000 ms early | 19, 15, 13, 5 | 1.60 s, the bot |
| 2,000 ms early | 25, 8, 1, 6 | 2.44 s, the bot |

The replay uses the real canceller. It searches for the delay itself, and with this recording it
still coped when the reference was a quarter of a second early. That help has an end, and a
two-second queue is beyond it.

The right moment is when the sound card asks for the audio. `LocalTransport` notes every piece it
hands to the sound card, and `drain_aec_reference_frames()` returns the notes. The few milliseconds
that the sound card still needs are part of the delay that the filter learns. The whole cleaning
stage of the bot then fits in a few lines:

<!-- BEGIN auto:snippet src=main.py symbol=clean_audio_pipeline -->
```python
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
```
<!-- END auto:snippet -->

Silence counts too. When nothing is playing, the reference is a row of zeros, so that both signals
keep running side by side.

After an interruption, `clear_audio()` empties the speaker's queue but leaves these notes alone. The
last word played is still in the air and its echo is on the way.

## When both talk at once

Step 3 above had a condition: *if only the bot is talking*. Barge-in is the moment when that stops
being true. The microphone now holds echo and your voice, and the filter takes your voice for a
mistake it has made. It starts to correct a list that was right.

This is called **double-talk**, and it is the last part of the probe's output:

```text
"echo_removed_db_while_the_user_talks_too": {
  "keeps_learning": -10,
  "stops_learning": 13
}
```

The filter that kept learning did harm. Below zero means that it added sound: what it left behind
was about three times as large as the echo it was meant to remove. The one that was frozen at the
moment the user began went on removing echo.

The probe knows when the user begins. A real canceller has to work that out from the same mixture,
and usually becomes careful instead of stopping: it takes smaller steps when what is left over does
not look like echo.

Real cancellers also have a second stage. A small loudspeaker at high volume rattles and distorts,
and [a filter like this one cannot model
that](https://www.speex.org/docs/manual/speex-manual/node7.html), because the distortion was never
in the reference. So whatever still sounds like the bot is turned down afterwards. While you both
talk, that can take bits of your words with it. The organisers of a contest for echo cancellers call
echo during double-talk ["difficult to suppress without significant distortion or
attenuation"](https://arxiv.org/pdf/2202.13290). If a bot understands you in silence but misses
words when you interrupt, this is the place to look. Lower the volume first.

## Noise reduction is a different job

A fan is not echo. Nobody can hand you a copy of what the fan played. Noise reduction has only the
microphone signal, and it asks a different question: which parts of this sound like speech? RNNoise,
which `--nr on` uses, is a small neural network. Every 10 ms it splits the sound into frequency
bands and turns down the bands in which it hears no speech.

```bash
uv run python docs/teaching/10-cleaning-signal/replay.py \
  --mic docs/teaching/10-cleaning-signal/recordings/noisy_alone.wav --aec off --nr on
```

In this recording a fan runs for five seconds and a user speaks in the middle. While only the fan is
running, the level drops from -34 to -69 dBFS. During the speech it drops by 1 or 2 dB. That is
impressive to listen to. For a voice agent it is worth less than it sounds, for three reasons.

**It cannot remove echo.** The bot's echo is speech, so noise reduction keeps it. On the first
recording, `--aec off --nr on` lowered the bot's voice by at most 1 dB, and the VAD fired for the
bot at 1.02 s. A television or a colleague at the next desk gets through for the same reason.

**It can damage the user.** In that same run the *user* came out 4 to 8 dB quieter. A network that
decides what is speech is sometimes wrong, and what it removes is gone.

**The next stages may not need it.** With the noise reduction off, our VAD ignored the fan and found
the user at 1.32 s; with it on, at 1.40 s. Speech recognisers have heard plenty of noise in
training. The [practitioners' guide](https://voiceaiandvoiceagents.com/) comes to the same
conclusion: noise reduction matters less to a voice agent than to a call between two people.

So leave it off, and switch it on when your own recordings show a problem that it solves.

## Echo first, then noise

If you use both, echo cancellation usually comes first. The canceller assumes that the room treats
every sound the same way, so that one list of numbers fits. Noise reduction turns bands up and down
every 10 ms. Run it first, and to the canceller the room seems to change every 10 ms.

With the two lines in `replay.py` swapped, the first recording still got rid of the bot, but in
every second the user's words came out 4 to 11 dB quieter than in the right order. WebRTC, the code
behind most browser calls, uses the [same
order](https://webrtc.googlesource.com/src/+/refs/heads/main/modules/audio_processing/audio_processing_impl.cc):
echo, then noise, then loudness.

Both come before the VAD. A detector that listens to the raw microphone has already reported the bot
as a user, and cleaning the sound afterwards does not take that back.

## Where should this run?

Echo cancellation needs both signals with steady timing between them. That is easiest right where
the loudspeaker and the microphone are.

| The user is on | Who should cancel the echo |
|---|---|
| Your own computer, through `LocalTransport` | EasyCat, by default. |
| A web page | The browser. EasyCat's own pages ask for it with `echoCancellation: true`. |
| A phone | The phone. |
| A device that sends raw audio over a WebSocket | The device. The server does not know when the sound was played. |

If you can choose, choose the device. Once it has done the work, a second canceller on the server
has little left to do, and what it gets no longer resembles the reference.

## How EasyCat does it

| In this chapter | In EasyCat | What it is for |
|---|---|---|
| `cancel_echo`, 14 lines | `LiveKitAEC` in `echo_cancellation.py`, the WebRTC canceller | It searches for the delay, copes with double-talk, and suppresses what is left. |
| `clean_audio_pipeline` | `session/_audio_router.py` feeds the reference, then `stages/audio.py` runs AEC and NR, then comes the VAD | The same order as here. |
| `drain_aec_reference_frames()` | The same method. Transports without it get the sent audio as reference, plus a `TransportDegraded` event with the reason `aec_reference_degraded` | The early-reference mistake is at least reported. |
| `fallback_policy="error"` | The default is a warning | See below. |
| `--nr on` | RNNoise if it is installed, else nothing | Off unless you ask for it. |

EasyCat's own canceller is on by default in two cases: with `LocalTransport`, and with the
`EasyConfig.browser()` preset, where it runs after the browser's. With WebSockets, WebTransport,
Twilio and Telnyx it is off, because it belongs at the other end. `enable_echo_cancellation=` in
`EasyConfig` overrides the default. If the browser already removes the echo and your users lose words
when they interrupt, try `EasyConfig.browser(enable_echo_cancellation=False)`.

Three things to check when a bot still interrupts itself:

- **Is the canceller really there?** If the package is missing, EasyCat logs a warning and puts in a
  stand-in, `passthrough`, that hands the audio on unchanged. The scripts here ask for an error
  instead, with `fallback_policy="error"`, and print which canceller they use: `livekit` is the
  real one, `off` means that you switched it off. Ask for the error in production too.
- **Is the reference arriving?** If handing it over fails once, EasyCat stops trying for the rest of
  the session.
- **Do the sample rates match?** The microphone signal and the reference must have the same rate,
  and the canceller accepts 8, 16, 24 and 48 kHz.

## Try breaking it

1. Replay the first recording with `--ref-early-ms` at 100, 250, 500, 750 and 1000. Where does the
   VAD begin to hear the bot?
2. Give the replay the wrong reference: pass `user_alone.wav` as `--ref`. It is shorter than the
   recording, so read the error, and say why the script refuses it and does not fill up with
   silence.
3. Live, with `main.py`: turn the volume up step by step until the bot interrupts itself again. What
   has changed that the canceller cannot learn?
4. Live: let it answer for ten seconds, then turn the laptop around or cover the loudspeaker with
   your hand. Listen for a moment in which it hears itself.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

Echo problems are hard to describe after the fact. "It stopped for no reason" is all that a user
will tell you. [Chapter 11](../11-journal/) is about the journal that these scripts have been
filling, and about finding out from it what happened.

## What changed in the code

Compared with chapter 9's `estimate.py`:

- `clean_audio_pipeline` sits between the microphone and the detector: reference, AEC, NR.
- `create_cleaners` builds both stages from the `--aec` and `--nr` flags and refuses stand-ins.
- `audio.config` is a new journal record that says which cleaners ran.
- The detector writes `vad.start` and `vad.stop` to the journal, so you can see false starts.
- `main` accepts another transport class. That is how `wrong_order.py` puts in its faulty reference.

<!-- BEGIN auto:diff prev=09-interruption prev_src=estimate.py src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>09-interruption/estimate.py</code></summary>

```diff
--- docs/teaching/09-interruption/estimate.py
+++ docs/teaching/10-cleaning-signal/main.py
@@ -1,15 +1,17 @@
-"""Chapter 9c: stop when the user speaks, and remember only what they heard.
-
-    uv run python docs/teaching/09-interruption/estimate.py
-
-``cancel.py`` stops the sound but leaves the model believing it said its whole
-reply. This version keeps a ledger while it speaks: which sentence each piece of
-audio belongs to, and how much of that audio the transport took. When you
-interrupt, it subtracts the audio that was still waiting to play and writes only
-the words before that point into the conversation history.
+"""Chapter 10: take the bot's own voice out of the microphone.
+
+    uv run python docs/teaching/10-cleaning-signal/main.py             # echo cancellation on
+    uv run python docs/teaching/10-cleaning-signal/main.py --aec off   # hear the problem
+    uv run python docs/teaching/10-cleaning-signal/main.py --nr on     # noise reduction too
+
+Chapter 9's bot stops when it hears speech. On a loudspeaker the first speech it
+hears is its own. Here every microphone chunk first goes through an echo canceller
+(AEC), which is told what the speaker has just played and subtracts it, and then,
+if you ask for it, through a noise reducer (NR). Only then does the VAD listen.

 Dependencies:
-    uv sync --extra quickstart --extra deepgram --group dev
+    uv sync --extra quickstart --extra deepgram --extra rnnoise --group dev
+    # quickstart brings the echo canceller, rnnoise the noise reducer
     export OPENAI_API_KEY=...
     export DEEPGRAM_API_KEY=...
     uv run easycat doctor
@@ -20,6 +22,7 @@

 from __future__ import annotations

+import argparse
 import asyncio
 import collections
 import os
@@ -34,6 +37,7 @@
 from easycat import CancelToken, LocalTransportConfig
 from easycat.audio_format import PCM16_MONO_24K, AudioChunk
 from easycat.debug.export import export_debug_bundle
+from easycat.echo_cancellation import EchoCancellationConfig, create_echo_canceller
 from easycat.events import (
     EventBus,
     STTEventType,
@@ -41,6 +45,7 @@
     VADStartSpeaking,
     VADStopSpeaking,
 )
+from easycat.noise_reduction import NoiseReducerConfig, create_noise_reducer
 from easycat.runtime import InMemoryRingBuffer, JournalRecordKind
 from easycat.runtime.capabilities import close_if_supported
 from easycat.session import split_at_sentence_boundaries
@@ -60,7 +65,7 @@
 END_SILENCE_MS = 500  # quiet the VAD needs before it says "stopped"
 PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
 RUNS_DIR = Path(__file__).parent / "runs"
-SESSION_ID = f"ch09c-estimate-{int(time.time())}"
+SESSION_ID = f"ch10-clean-{int(time.time())}"

 MAX_QUEUED_MS = 2_000  # stop sending while this much audio is waiting to play
 PLAYOUT_POLL_S = 0.02
@@ -124,22 +129,60 @@
         return " ".join(part for part in heard if part)


+# ── Cleaning ──────────────────────────────────────────────────────
+
+
+class Off:
+    """Stands in for a stage that is switched off."""
+
+    async def process(self, chunk):
+        return chunk
+
+    def feed_reference(self, chunk) -> None:
+        pass
+
+    def version_info(self) -> dict[str, str]:
+        return {"provider": "off"}
+
+
+async def clean_audio_pipeline(transport, aec, nr):
+    """Microphone, then AEC, then NR. The detector gets what comes out."""
+    async for chunk in transport.receive_audio():
+        # First tell the canceller what the speaker has just played, so that
+        # it knows the sound before its echo turns up in the microphone.
+        for played in transport.drain_aec_reference_frames():
+            aec.feed_reference(played)
+        chunk = await aec.process(chunk)
+        chunk = await nr.process(chunk)
+        yield chunk
+
+
 # ── Listening ─────────────────────────────────────────────────────


 class MiniTurnDetector:
-    """Unchanged from chapter 4."""
+    """Chapter 4's detector. It also writes the VAD's decisions to the journal."""

     def __init__(
         self,
         vad,
+        journal,
         preroll_frames: int = PREROLL_FRAMES,
         silence_wait_ms: int = END_SILENCE_MS,
     ) -> None:
         self._vad = vad
+        self._journal = journal
         self._preroll: collections.deque[AudioChunk] = collections.deque(maxlen=preroll_frames)
         self._silence_wait_ms = silence_wait_ms
         self._speaking = False
+
+    def _record(self, name: str) -> None:
+        self._journal.append(
+            kind=JournalRecordKind.EVENT,
+            name=name,
+            session_id=SESSION_ID,
+            data={"stage": "vad", "t_ms": time.monotonic() * 1000},
+        )

     async def frames(self, audio_iter):
         async for chunk in audio_iter:
@@ -147,11 +190,13 @@
             for ev in vad_events:
                 if isinstance(ev, VADStartSpeaking):
                     self._speaking = True
+                    self._record("vad.start")
                     yield "speech_started", None
                     while self._preroll:
                         yield "frame", self._preroll.popleft()
                 elif isinstance(ev, VADStopSpeaking):
                     self._speaking = False
+                    self._record("vad.stop")
                     # VAD speaks up only after the wait, so the user's last
                     # sound was that long ago.
                     yield "speech_ended", time.monotonic() - self._silence_wait_ms / 1000
@@ -161,9 +206,9 @@
                 self._preroll.append(chunk)


-async def mic_producer(detector, transport, queue: asyncio.Queue) -> None:
+async def mic_producer(detector, cleaned_audio, queue: asyncio.Queue) -> None:
     """Listen for the whole call, also while the bot is talking."""
-    async for tag, chunk in detector.frames(transport.receive_audio()):
+    async for tag, chunk in detector.frames(cleaned_audio):
         await queue.put((tag, chunk))


@@ -424,13 +469,30 @@
     print(f"\nWrote bundle → {path}")


-async def main() -> None:
+def create_cleaners(aec_flag: str, nr_flag: str):
+    """Build both stages. ``fallback_policy="error"``: no silent stand-ins here."""
+    aec, nr = Off(), Off()
+    if aec_flag == "on":
+        aec = create_echo_canceller(EchoCancellationConfig(enabled=True, fallback_policy="error"))
+    if nr_flag == "on":
+        nr = create_noise_reducer(NoiseReducerConfig(fallback_policy="error"))
+    return aec, nr
+
+
+def parse_args() -> argparse.Namespace:
+    parser = argparse.ArgumentParser(description="A bot you can interrupt without headphones.")
+    parser.add_argument("--aec", choices=("on", "off"), default="on", help="echo cancellation")
+    parser.add_argument("--nr", choices=("on", "off"), default="off", help="noise reduction")
+    return parser.parse_args()
+
+
+async def main(aec_flag: str, nr_flag: str, transport_type=LocalTransport) -> None:
+    """``transport_type`` is there for wrong_order.py, which swaps in a faulty one."""
     if not (os.getenv("OPENAI_API_KEY") and os.getenv("DEEPGRAM_API_KEY")):
         raise SystemExit("Set OPENAI_API_KEY and DEEPGRAM_API_KEY.")

-    print("Wear headphones. Nothing here cancels echo yet, so on speakers the bot hears itself.")
     journal = InMemoryRingBuffer(capacity=10_000)
-    transport = LocalTransport(LocalTransportConfig(audio_format=PCM16_MONO_24K))
+    transport = transport_type(LocalTransportConfig(audio_format=PCM16_MONO_24K))

     def stt_factory():
         return create_stt("deepgram", sample_rate=24000, event_bus=EventBus())
@@ -440,31 +502,48 @@
             resources.push_async_callback(transport.disconnect)
             await transport.connect()

+            aec, nr = create_cleaners(aec_flag, nr_flag)
+            resources.push_async_callback(close_if_supported, nr)
+            resources.push_async_callback(close_if_supported, aec)
+            backends = {
+                "aec": aec.version_info()["provider"],
+                "nr": nr.version_info()["provider"],
+            }
+            print(f"Echo cancellation: {backends['aec']}   Noise reduction: {backends['nr']}")
+            journal.append(
+                kind=JournalRecordKind.EVENT,
+                name="audio.config",
+                session_id=SESSION_ID,
+                data={"stage": "audio", **backends, "transport": transport_type.__name__},
+            )
+
             vad = create_vad(VADConfig(min_silence_duration_ms=END_SILENCE_MS))
             resources.push_async_callback(close_if_supported, vad)
-            detector = MiniTurnDetector(vad)
+            detector = MiniTurnDetector(vad, journal)

             client = AsyncOpenAI()
             resources.push_async_callback(close_if_supported, client)
             tts = create_tts("openai")
             resources.push_async_callback(close_if_supported, tts)

-            print("Stops when you speak, and remembers what you heard. Ctrl-C to stop.\n")
-
+            print("Loudspeaker, no headphones. Start at low volume. Ctrl-C to stop.\n")
+
+            cleaned = clean_audio_pipeline(transport, aec, nr)
             mic_queue: asyncio.Queue = asyncio.Queue()
             try:
                 await asyncio.gather(
-                    mic_producer(detector, transport, mic_queue),
+                    mic_producer(detector, cleaned, mic_queue),
                     coordinator(mic_queue, stt_factory, client, tts, transport, journal),
                 )
             except (KeyboardInterrupt, asyncio.CancelledError):
                 pass
     finally:
-        write_bundle(journal, SESSION_ID)
+        write_bundle(journal, f"{SESSION_ID}-aec{aec_flag}-nr{nr_flag}")


 if __name__ == "__main__":
+    args = parse_args()
     try:
-        asyncio.run(main())
+        asyncio.run(main(args.aec, args.nr))
     except KeyboardInterrupt:
         pass
```

</details>
<!-- END auto:diff -->
