# Chapter 1 — Echo

<!-- BEGIN auto:navigation -->
**Progress: 2 of 16** · [← Chapter 0 — Hello, Audio](../00-hello-audio/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 2 — Transcribe →](../02-transcribe/)
<!-- END auto:navigation -->

> Connect the microphone to the speaker, live, and keep it running. By the end you can explain
> where the delay in your own echo comes from, and why a voice has gaps when a computer is busy.

## Live audio does not wait

In chapter 0 you recorded, and then you played. Every sample was there before the first one was
needed. In a conversation both happen at once, and neither device can be paused:

- The **microphone** delivers a new chunk every 20 ms, whether or not anyone collects it.
- The **speaker** needs a new chunk every 20 ms. If there is none, it plays silence, and you hear a
  gap or a click.

Between them sits your Python program. It cannot promise to be ready every 20 ms. It may be parsing
a reply from a server, or the operating system may have given the processor to your browser for a
moment. So nearly everything in this chapter is about one question: how do you connect two devices
that are never late to a program that sometimes is?

## Prerequisites

- [Chapter 0](../00-hello-audio/) for samples, sample rate and chunks.
- `uv sync --extra local --group dev`
- A mic and speakers, and headphones if you have them. The section on howling explains why.

There is still no API key and no network.

## Run it

```bash
uv run python docs/teaching/01-echo/main.py
```

Say something short, like "tock", and listen for the copy. Once a second the script also prints how
much audio is in line for the speaker:

```text
Wear headphones. On speakers, the echo feeds itself and howls.
Echoing mic to speakers. Ctrl-C to stop.
    60 ms of audio is waiting for the speaker
    60 ms of audio is waiting for the speaker
```

Now make the delay obvious, and keep talking while you hear yourself:

```bash
uv run python docs/teaching/01-echo/main.py --delay-ms 500
```

Most people slow down or stumble. Half a second between a sound and its effect is hard to ignore,
and later chapters spend a lot of effort on delays shorter than that.

## The loop

The heart of the script is one function:

<!-- BEGIN auto:snippet src=main.py symbol=echo -->
```python
async def echo(transport, delay_ms: float = 0) -> tuple[int, int]:
    """Send every chunk that comes from the microphone to the speaker.

    ``receive_audio()`` hands over a chunk as soon as the microphone has
    filled one, and lets everything else run while it waits.
    ``send_audio()`` puts a chunk in line for the speaker and returns at
    once. It answers ``False`` if the line was full and audio was dropped.
    """
    audio = transport.receive_audio()
    if delay_ms:
        audio = delayed(audio, delay_ms)

    accepted = dropped = 0
    async for chunk in audio:
        if await transport.send_audio(chunk):
            accepted += 1
        else:
            dropped += 1
    return accepted, dropped
```
<!-- END auto:snippet -->

`transport` is the object that owns the microphone and the speaker. `async for` waits for the next
chunk, and while it waits, Python is free to run something else. That matters more than it looks.
From chapter 2 on, the program has to listen, talk to a server and play a reply all at the same
time. Python's `asyncio` does that with one thread, the **event loop**, which switches between
tasks whenever one of them reaches an `await` and has to wait.

## Two threads and two queues

One thread that switches between tasks is a poor place for work with a deadline every 20 ms. So the
devices get a thread of their own. The audio driver calls a small function there each time the
microphone has filled a chunk or the speaker needs one. That function has one rule: be quick and
never wait for anything.

The two threads meet only at two queues:

```mermaid
flowchart LR
    subgraph audio [Audio thread: every 20 ms, never waits]
        Mic([Microphone])
        Spk([Speaker])
    end
    subgraph loop [Event loop: your code, sometimes late]
        Echo["async for chunk in receive_audio():<br/>await send_audio(chunk)"]
    end
    Mic --> In[["Inbound queue<br/>holds up to 4 s"]] --> Echo
    Echo --> Out[["Outbound queue<br/>holds up to 10 s"]] --> Spk
```

The queues are the answer to the question above. When your code is late, microphone chunks collect
in the first queue and nothing is lost. Meanwhile the speaker lives off the second queue. A queue
turns "must be ready every 20 ms" into "must be ready before the queue is empty".

## Why wait before the first sound

The second queue only helps if there is something in it. Suppose you play every chunk the moment it
arrives. The queue is then always empty, and the first chunk that arrives late leaves a gap.

So a player collects a few chunks before it makes its first sound. That small reserve is called a
**jitter buffer**, after *jitter*, the variation in arrival times. EasyCat's `LocalTransport`
collects three chunks, and those are the 60 ms you saw in the output. (If yours says 40, the speaker
had just taken one of the three.)

The next script plays 24 chunks through such a buffer. Most arrive on time and two bunches are up
to 48 ms late. Time is simulated, so you get the same result every run.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** Chunks are 20 ms long, and now and then one arrives up to 48 ms late. How many
> should the speaker collect before it starts, so that you never hear a gap? What does that cost?
>
> ```bash
> uv run python docs/teaching/01-echo/buffer_probe.py
> ```
>
> **Look for:** starting at once gives two gaps and waiting for three chunks gives none, yet both
> end up 50 ms behind.
>
> **Then explain:** Say why the run that started at once ends up just as late, and why you would
> rather wait before the first word.
<!-- END auto:offline-checkpoint -->

In the strips below one character is 20 ms: `.` is the wait before the first sound, `#` is sound,
and `_` is a gap. "Behind" is the time between recording a chunk and playing it.

```text
start with 1 chunk    ####_#####_###############       2 gaps   10 ms behind, then 50
start with 2 chunks   .#########_###############       1 gap    30 ms behind, then 50
start with 3 chunks   ..########################       0 gaps   50 ms behind throughout
start with 6 chunks   .....########################    0 gaps  110 ms behind throughout
```

Look at the first and the third row. The run that started at once looked faster, yet it ended 50 ms
behind as well. Each gap pushes everything after it back by 20 ms, and the speaker never gets that
time back, because it cannot play faster than real time. Both runs paid the same price. One paid it
as silence before the first word, where nobody can hear it, and the other in the middle of a word.
The last row waits longer than the lateness requires and gets nothing for it but delay.

On one computer 60 ms is plenty. On a mobile network the lateness is larger and changes from minute
to minute, and choosing the size well is harder.

## Where your echo's delay comes from

Follow one "tock" through the program:

| Step | Cost |
|---|---|
| The microphone fills a chunk before anyone sees it | 20 ms |
| The driver keeps a little audio of its own, in and out | depends on your system |
| Your loop takes the chunk and sends it on | well under 1 ms |
| The chunk stands in line behind the reserve | about 60 ms |

You will go through this kind of list again in every later chapter, with new rows for the speech
recognizer, the language model and the voice. The habit worth forming now is to ask of each step
where audio is waiting and why.

## Too much, and too late

**Sending faster than real time.** `send_audio()` returns as soon as the chunk is in line. A
synthetic voice can produce a 12-second reply in one second, and all of it goes into the queue. The
checkpoint shows what happens: 10 seconds fit and the last 2 are dropped. `send_audio()` returns
`False` for those, and the script counts them.

It follows that "sent" and "played" can be many seconds apart. If the user interrupts now, up to 10
seconds of old speech are still in line, and somebody has to throw them away. That is a large part
of [chapter 9](../09-interruption/).

**Blocking the loop.** Suppose one step in your loop takes a whole second, once, without an
`await`. A `time.sleep(1)` does that. Nothing else in the program runs for that second, but the
microphone keeps going. Fifty chunks pile up. Afterwards your loop forwards them in an instant, and
they all stand in line for the speaker. You lose nothing, and the echo is one second late *from
then on*. Nothing in this program ever catches up.

Block it for 5 seconds and the inbound queue, which holds 4, overflows: one second of speech is
gone and the rest is 4 seconds late. EasyCat logs `Inbound mic audio queue full — dropping frame`.
In a real program the culprit is rarely called `time.sleep`. It is a database call without `await`,
a large JSON file, or a slow calculation. This is why the most important rule in voice code is
**never block the event loop**.

## Why speakers howl

Without headphones, the microphone hears the speaker. Your "tock" comes out, goes back in, comes
out again, and so on. What happens next depends on one number, how loud the copy is compared with
the sound before it:

- At 0.8 times, each round is quieter. After 25 rounds it is down to 0.4 % and gone.
- At 1.2 times, each round is louder. After 25 rounds it has grown about 95 times and hits the
  ceiling.

The second case is the howl you know from microphones held near a loudspeaker. In a voice bot the
same path has a quieter effect that is just as bad: the bot hears its own voice and answers itself.
[Chapter 10](../10-cleaning-signal/) removes the bot's voice from the microphone signal. Until
then, wear headphones.

## How EasyCat does it

You have been using the real thing. `LocalTransport` is what an EasyCat voice bot runs on when it
uses your computer's own microphone and speaker. Four methods are all that the rest of the
framework needs from it:

```python
async def connect(self) -> None: ...
async def disconnect(self) -> None: ...
def receive_audio(self) -> AsyncIterator[AudioChunk]: ...
async def send_audio(self, chunk: AudioChunk) -> bool: ...
```

This set is EasyCat's `Transport` protocol (`src/easycat/providers.py`; it also has a small
`version_info()` for diagnostics). A phone line, a browser and a WebSocket each have a class with
the same methods, so `echo()` would work with them unchanged.

| This chapter | EasyCat | What it prevents |
|---|---|---|
| `echo()` passes each chunk straight on | `AudioRouter` in `session/` takes each chunk through echo removal, noise reduction, voice detection and speech-to-text | the bot hearing itself or the room |
| You notice drops in a counter | A full inbound queue also emits a `TransportDegraded` event, which ends up in the session's journal | "the bot ignored half my sentence" with no trace of why |
| A 12-second reply sent at once loses its end | The session stays about 5 seconds ahead of the speaker and keeps the rest in a longer queue of its own | long answers that stop in the middle |
| Whatever is in line gets played | `clear_audio()` empties the outbound queue | a bot that talks on for seconds after you interrupt |
| The script prints `pending_playout_ms()` | The session counts the bot as speaking until this reaches 0 | missing an interruption near the end of a reply, or hanging up in the middle of "goodbye" |

## Try breaking it

1. Run with `--delay-ms 50`, `200` and `500`. At which one do you start to hear a second voice
   instead of a fuller one? At which one is it hardest to keep talking?
2. Import `time` and put `time.sleep(0.2)` inside the loop in `echo()`, so that handling a 20 ms
   chunk takes 200 ms. Predict what you hear. Then look for the line that should appear once a
   second. Why does it come once at most, and then stay away?
3. Replace it with `await asyncio.sleep(0.2)`. The event loop is free again and the line comes
   back. Does the echo get any better? Exercise 2 works out what happens next.

<details markdown="1">
<summary>Answer to 2</summary>

`await` gives other tasks a turn only when it really has to wait. While one chunk is being handled for
200 ms, ten new ones arrive, so the next ten `await`s have nothing to wait for. Those ten take two
seconds, and in that time a hundred arrive. Each stretch without a pause is ten times as long as the
one before.

</details>

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You can now keep audio flowing in both directions without waiting for it. In
[chapter 2](../02-transcribe/) the chunks from the microphone go to a speech recognizer instead of
the speaker, and text starts coming back while you are still talking.

## What changed in the code

- `sounddevice` calls are gone. `LocalTransport` owns the devices, their thread and the queues.
- Recording a fixed 3 seconds became `async for chunk in transport.receive_audio()`, which has no
  end.
- `delayed()` wraps the microphone stream and hands on the same chunks later. Later chapters build
  whole pipelines out of steps like this.
- `watch_queue()` runs next to the echo as a second task on the same event loop.

<!-- BEGIN auto:diff prev=00-hello-audio src=main.py -->
<details markdown="1">
<summary>Every line that changed since <code>00-hello-audio/main.py</code></summary>

```diff
--- docs/teaching/00-hello-audio/main.py
+++ docs/teaching/01-echo/main.py
@@ -1,133 +1,85 @@
-"""Chapter 0 — Hello, Audio.
+"""Chapter 1 — Echo.
 
-Record 3 seconds from the microphone, print what the numbers say, then
-play the recording back four ways: as it is, the way a phone would carry
-it, with the wrong sample rate, and in chunks of three sizes.
+Mic → speaker, continuously, through EasyCat's ``Transport`` protocol.
+Runs until Ctrl-C.
 
 Dependency:
     uv sync --extra local --group dev
 
-Run:
-    uv run python docs/teaching/00-hello-audio/main.py
+Run, with headphones on:
+    uv run python docs/teaching/01-echo/main.py
+    uv run python docs/teaching/01-echo/main.py --delay-ms 500
 """
 
 from __future__ import annotations
 
-import time
+import argparse
+import asyncio
+import collections
+import logging
+from collections.abc import AsyncIterator
 
-import numpy as np
-import sounddevice as sd
-from pcm_lab import FULL_SCALE, dbfs, keep_below
-
-SAMPLE_RATE = 16_000
-DURATION_S = 3
-CHANNELS = 1
-DTYPE = np.int16
+from easycat import LocalTransportConfig
+from easycat.audio_format import AudioChunk
+from easycat.transports.local import LocalTransport
 
 
-def record(seconds: int) -> np.ndarray:
-    """Block for `seconds` while capturing mono int16 at 16 kHz."""
-    print(f"Recording {seconds}s... speak now.")
-    samples = sd.rec(
-        frames=seconds * SAMPLE_RATE,
-        samplerate=SAMPLE_RATE,
-        channels=CHANNELS,
-        dtype="int16",
-    )
-    sd.wait()
-    return samples[:, 0]  # drop the channel dim; we're mono
+async def echo(transport, delay_ms: float = 0) -> tuple[int, int]:
+    """Send every chunk that comes from the microphone to the speaker.
+
+    ``receive_audio()`` hands over a chunk as soon as the microphone has
+    filled one, and lets everything else run while it waits.
+    ``send_audio()`` puts a chunk in line for the speaker and returns at
+    once. It answers ``False`` if the line was full and audio was dropped.
+    """
+    audio = transport.receive_audio()
+    if delay_ms:
+        audio = delayed(audio, delay_ms)
+
+    accepted = dropped = 0
+    async for chunk in audio:
+        if await transport.send_audio(chunk):
+            accepted += 1
+        else:
+            dropped += 1
+    return accepted, dropped
 
 
-def explain(samples: np.ndarray) -> None:
-    """Print the byte count and the loudness of a recording."""
-    buffer = samples.tobytes()
-    width = np.dtype(DTYPE).itemsize
-    predicted = DURATION_S * SAMPLE_RATE * width * CHANNELS
-    print(
-        f"  Math:     {DURATION_S} s × {SAMPLE_RATE} samples/s × {width} bytes/sample "
-        f"× {CHANNELS} channel = {predicted} B"
-    )
-    print(f"  Actual:   {len(buffer)} B")
-
-    # Skip the first half second: most people have not started talking yet.
-    middle = samples[SAMPLE_RATE // 2 :]
-    print(f"  10 samples in a row: {middle[:10].tolist()}")
-
-    peak = int(np.abs(samples.astype(np.int32)).max())
-    clipped = "  <- clipped, move back" if peak >= FULL_SCALE - 1 else ""
-    print(f"  Peak:     {peak} of {FULL_SCALE}{clipped}")
-    print(f"  Loudness: {dbfs(samples):.1f} dBFS on average over the recording")
-    # Loudest and quietest 20 ms: roughly your voice and your room.
-    blocks = samples[: len(samples) // 320 * 320].reshape(-1, 320)
-    levels = sorted(dbfs(block) for block in blocks)
-    print(f"  Loudest 20 ms: {levels[-1]:.1f} dBFS   Quietest 20 ms: {levels[0]:.1f} dBFS")
+async def delayed(audio: AsyncIterator[AudioChunk], delay_ms: float) -> AsyncIterator[AudioChunk]:
+    """Hold each chunk back until ``delay_ms`` of newer audio has arrived."""
+    held: collections.deque[AudioChunk] = collections.deque()
+    async for chunk in audio:
+        held.append(chunk)
+        if sum(waiting.duration_ms for waiting in held) > delay_ms:
+            yield held.popleft()
 
 
-def play_one_shot(samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> None:
-    """Play the whole buffer in a single blocking call."""
-    sd.play(samples, sample_rate)
-    sd.wait()
+async def watch_queue(transport: LocalTransport) -> None:
+    """Once a second, print how much audio is in line for the speaker."""
+    while True:
+        await asyncio.sleep(1)
+        print(f"  {transport.pending_playout_ms():4.0f} ms of audio is waiting for the speaker")
 
 
-def play_chunked(samples: np.ndarray, chunk_ms: int) -> None:
-    """Play the recording as if it were arriving live, one chunk at a time.
-
-    A live source has to collect a whole chunk before it can pass it on.
-    This recording is already complete, so the wait is simulated by
-    sleeping for one chunk before the first write.
-
-    ``latency="low"`` and a matching ``blocksize`` ask the sound driver
-    not to add a large buffer of its own, which would hide the difference
-    between a 10 ms and a 200 ms chunk.
-    """
-    chunk_samples = SAMPLE_RATE * chunk_ms // 1000
-    requested_at = time.monotonic()
-    print(f"  chunk_ms={chunk_ms:>4}  collecting first chunk...", flush=True)
-    time.sleep(chunk_ms / 1000)
-
-    # The context manager starts the stream, and closes it even on Ctrl-C.
-    with sd.OutputStream(
-        samplerate=SAMPLE_RATE,
-        channels=CHANNELS,
-        dtype="int16",
-        blocksize=chunk_samples,
-        latency="low",
-    ) as stream:
-        first_chunk = samples[:chunk_samples].reshape(-1, CHANNELS)
-        stream.write(first_chunk)
-        first_write_return = time.monotonic()
-        for offset in range(chunk_samples, len(samples), chunk_samples):
-            block = samples[offset : offset + chunk_samples].reshape(-1, CHANNELS)
-            stream.write(block)
-
-    # The driver has accepted the first chunk by now. The speaker is a
-    # little later still, so trust your ears over this number.
-    print(
-        "    "
-        f"time-to-first-write-return={1000 * (first_write_return - requested_at):6.1f}ms  "
-        f"total={time.monotonic() - requested_at:.2f}s"
-    )
-
-
-def main() -> None:
-    samples = record(DURATION_S)
-
-    print("\nWhat you recorded:")
-    explain(samples)
-
-    print("\nPlayback, as recorded")
-    play_one_shot(samples)
-
-    print("Playback, with everything above 4 kHz removed (an 8 kHz phone line)")
-    play_one_shot(keep_below(samples, 4_000))
-
-    print("Playback, with the same bytes labelled 24 kHz")
-    play_one_shot(samples, 24_000)
-
-    print("\nPlayback, in live-sized chunks:")
-    for chunk_ms in (10, 50, 200):
-        play_chunked(samples, chunk_ms)
+async def main(delay_ms: float) -> None:
+    print("Wear headphones. On speakers, the echo feeds itself and howls.")
+    transport = LocalTransport(LocalTransportConfig())
+    await transport.connect()
+    print("Echoing mic to speakers. Ctrl-C to stop.")
+    watcher = asyncio.create_task(watch_queue(transport))
+    try:
+        accepted, dropped = await echo(transport, delay_ms)
+        print(f"Echo stream ended: accepted={accepted}, dropped={dropped}")
+    finally:
+        watcher.cancel()
+        await transport.disconnect()
 
 
 if __name__ == "__main__":
-    main()
+    logging.basicConfig()  # EasyCat keeps its warnings to itself unless logging is set up
+    parser = argparse.ArgumentParser(description="Echo the microphone to the speaker.")
+    parser.add_argument("--delay-ms", type=float, default=0, help="extra delay before playback")
+    try:
+        asyncio.run(main(parser.parse_args().delay_ms))
+    except KeyboardInterrupt:
+        pass
```

</details>
<!-- END auto:diff -->
