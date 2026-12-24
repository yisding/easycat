# Chapter 10 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 11 — The Journal as Mental Model →](../11-journal/)
<!-- END auto:navigation -->

Tasks 1, 2, 3 and 5 need no microphone and no keys.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Give the canceller a longer memory

**Task.** With a 64 ms memory, the small canceller could do nothing about a reference that came
500 ms early. In `echo_canceller_probe.py`, change `FILTER_MS` to 16, and then to 600. Before each
run, predict two things for all three references: which delay it learns, and whether it removes the
echo well, badly or not at all.

```bash
uv run python docs/teaching/10-cleaning-signal/echo_canceller_probe.py
```

What does the longer memory cost? Set `FILTER_MS` back to 64 when you are done.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The echo comes 30 ms after its reference when the reference is on time, 50 ms after it when it is
20 ms early, and 530 ms after it when it is 500 ms early. Compare each number with the memory.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

With 16 ms no case fits. The filter still removes a few dB, because speech repeats itself: a
vowel a few milliseconds ago looks a lot like the same vowel now.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

With 600 ms it learns 30, 50 and 530, and even the reference that came half a second early works.
The price is in the first row: after the first second it removes 10 to 19 dB, where the short memory
removed 17 to 25 dB. It also does nine times the work for every sample. A two-second queue would
need more than three times that memory.

</details>
<!-- END auto:exercise-hints -->

## 2. How fast should it learn?

**Task.** `STEP` says how much of each mistake is corrected. Predict what happens in the first
second, and while the user talks too, with `STEP = 1.0` and with `STEP = 0.02`. Then run the probe
with both values and fill in the table:

| `STEP` | Removed in second 1 | User talks too, keeps learning | User talks too, stops learning |
|---|---|---|---|
| 0.02 | | | |
| 0.2 | 9 dB | -10 dB | 13 dB |
| 1.0 | | | |

If you were allowed to change `STEP` during the call, when would you make it large and when small?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

A large step learns the room quickly. It learns nonsense just as quickly.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

0.02 gives 4, -3 and 10. 1.0 gives 14, -12 and 6.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Large at the start and after the room has changed, small once the rest is quiet, close to zero
while the user is speaking. That is in short what real cancellers do, and the hard part is
telling these situations apart.

</details>
<!-- END auto:exercise-hints -->

## 3. Ask noise reduction to do the wrong job

**Task.** Install noise reduction with
`uv sync --extra quickstart --extra deepgram --extra rnnoise --group dev`. (Deepgram is in the list
because task 4 needs it, and `uv sync` removes what you do not name.) Predict when
the VAD first hears someone if you clean the recording with noise reduction only, then with both.

```bash
uv run python docs/teaching/10-cleaning-signal/replay.py \
  --mic docs/teaching/10-cleaning-signal/recordings/speakerphone_loop.mic.wav \
  --ref docs/teaching/10-cleaning-signal/recordings/speakerphone_loop.ref.wav \
  --aec off --nr on
```

Run it again with `--aec on --nr on`. Then swap the two `process` lines in `replay.py`, so that
noise reduction comes first, and run it a third time. In which run is the user loudest in seconds 6
and 7? Undo the swap.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The user starts at 4.5 s. A VAD start before that is the bot.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

With noise reduction only, the VAD fires at about 1.0 s, almost as if nothing had been done. The
bot's echo is speech, so it stays.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

With both in the right order the VAD fires at about 5.0 s, and seconds 6 and 7 come out at -32 and
-27 dBFS. That is the loudest of the three runs. Noise reduction alone gives -34 and -29. With the
order swapped the VAD fires at about the same time as in the right order, but the two seconds are
at -39 and -30. The bot is gone in both, so a test that checks only for false starts would not
notice the difference.

</details>
<!-- END auto:exercise-hints -->

## 4. Find your loudest safe volume

**Task.** Run `main.py` on your loudspeaker. Ask for a long answer at 20, 40, 60, 80 and 100%
volume, and stay quiet while the bot talks. For each volume, write down whether it interrupted
itself. Then, at the loudest volume that worked, interrupt it, and compare the `user:` line with
what you said.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Every false start shows up as an extra `user:` line with the bot's own words, or as a
`history, bot (interrupted)` line that you did not cause.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Small loudspeakers distort when they are loud. The distortion is not in the reference, so no
filter can predict it.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Look for missing or wrong words at the beginning of what you said. That is where your voice and
the echo overlapped, and where suppression costs you most.

</details>
<!-- END auto:exercise-hints -->

## 5. Decide where the echo goes away

**Task.** For each product, say where the echo should be cancelled, whether you would switch
EasyCat's canceller on, and what you would test first.

- A help button on a website.
- A telephone line for a dentist.
- A kiosk in a noisy station, with its own microphone and loudspeaker, running `LocalTransport`.
- A battery-powered speaker that streams raw microphone audio to your server over a WebSocket.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Ask who knows exactly when each sound was played.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The browser and the phone handle the first two before the audio reaches you. On the kiosk your
program is the only one that can. Test it at full volume, with a crowd around it.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The battery speaker has to do it itself. Your server knows when it sent the audio, and not when
it was played, and that is `wrong_order.py` with a network in between.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. A bot stops after four words, and nobody spoke. What happened, step by step?
2. Why can you not simply subtract what was sent to the speaker?
3. What does an adaptive filter store, and what does it do when something is left after subtracting?
4. Why is `send_audio` the wrong place to collect the reference?
5. What goes wrong in the filter when you and the bot talk at the same time?
6. Why does noise reduction leave the bot's echo alone, and why does it come after the canceller?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 10 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 11 — The Journal as Mental Model →](../11-journal/)
<!-- END auto:exercise-completion -->
