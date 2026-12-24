# Chapter 9 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 10 — Cleaning the Signal →](../10-cleaning-signal/)
<!-- END auto:navigation -->

Tasks 1, 2 and 3 need no microphone and no keys.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. How long may the queue be?

**Task.** `heard_probe.py` uses the real limit from `estimate.py`, so you can change the limit and
see what it does. In `estimate.py`, change `MAX_QUEUED_MS` from `2_000` to `10_000`. Predict what
happens to `text_sent`, `text_heard` and `estimate`, then run:

```bash
uv run python docs/teaching/09-interruption/heard_probe.py --at 4
```

Now ask the opposite question. A short queue means that there is less to throw away, so why not
100 ms? Say what would have to go wrong for you to hear the difference, then try it in the probe and
look at `estimate`. Undo the change afterwards.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The speaker plays at the same speed whatever is waiting behind it.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

`text_sent` now ends in "a cup of stock. Let", 28 words past what was heard. `text_heard` and
`estimate` do not move, because the estimate subtracts the queue, however long it is.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The queue is also a reserve. With 100 ms in it, a voice service that pauses for 200 ms leaves a
gap in the middle of a word. That is the jitter buffer from chapter 1. The estimate gets worse too:
it says "butter until it", two words too many. With so little in stock, the sentence that you
interrupt is still being made, and its length has to be guessed.

</details>
<!-- END auto:exercise-hints -->

## 2. Lose the question

**Task.** In `next_turn_probe.py` your second question reaches the model. Break that. At the very end
of `route_barge_in` in `estimate.py`, change `return None, False` to
`return None, True`. Say what a user would notice, then run:

```bash
uv run python docs/teaching/09-interruption/next_turn_probe.py
```

Follow `consumed` through `coordinator` and name the line that no longer runs. Undo the change.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The bot still stops. Everything inside `route_barge_in` works as before.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The probe prints `estimate.py: the model never got the second question`.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

`if consumed: continue` skips the code that opens an STT stream on `speech_started`. The frames
that follow find no open stream, so your words are dropped. The user hears a bot that stops
politely and then says nothing.

</details>
<!-- END auto:exercise-hints -->

## 3. What did the caller hear?

**Task.** A caller interrupts 7 seconds after the bot started to speak. You have three pieces of
information:

- your program sent 12 s of audio, all of it within the first two seconds;
- the phone company has confirmed that the first 5 s were played;
- the confirmation is one second old.

What is the most that the caller can have heard, and what is the least? Which number would you use
to shorten the history? Then two more cases:

- After you sent `clear`, a confirmation arrives for all 12 seconds. What does it tell you?
- Nobody interrupts. When can your program say that the bot has stopped speaking?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Audio plays at normal speed, so the clock gives an upper limit.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

At most 7 s, because only 7 s have passed. At least 5 s, because that much is confirmed. The
truth is probably close to 6 s, since the confirmation is a second old.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The late confirmation tells you nothing about what was heard. Twilio returns marks for audio that
was cleared as well. A program that believes it puts 12 s into the history.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

By the clock, 12 s after the first piece was sent, although the sending took only two. The
confirmations run about a second behind on this line, so the caller hears the last word somewhere
between 12 and 13 s. If your next step is to hang up, wait for the last confirmation.

</details>
<!-- END auto:exercise-hints -->

## 4. Move the trigger

**Task.** `min_speech_duration_ms` decides how much speech counts as an interruption. In
`estimate.py`, add it to the call `VADConfig(min_silence_duration_ms=END_SILENCE_MS)`, and try 100,
250 and 500. With 500, also set `PREROLL_FRAMES` to 35, and say why that is necessary. For each
value, ask for the recipe four times, and during the answer do one of these:

| You | 100 ms | 250 ms | 500 ms |
|---|---|---|---|
| cough | | | |
| say "mm-hm" | | | |
| say "stop" | | | |
| say "sorry, what came after the onion?" | | | |

Write down whether the bot stopped, and whether it stopped too early, too late or just right.
Predict the table first. Is there a value that gets all four rows right?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The line `history, bot (interrupted)` tells you that the detector fired during the answer. And a
VAD that is sure after 500 ms needs a pre-roll that reaches back further than 460 ms.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

"Stop" is a short word. Said quickly it can be shorter than 500 ms, and then the slowest setting
ignores the clearest request of the four.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Length alone cannot separate "mm-hm" from "stop", so no value gets every row right. That is why
the table in the chapter has rows about recognised words and about resuming.

</details>
<!-- END auto:exercise-hints -->

## 5. Write a rule for tools

**Task.** The caller says "book the table for eight", the bot starts a booking tool and says "one
moment", and the caller interrupts with "actually, make it nine". Write down, in two or three
sentences each, what your program should do if the interruption arrives

- before the booking request was sent,
- after it was sent, but before the answer came back,
- after the booking was confirmed, while the bot was reading the confirmation out.

For each case, also write what the history has to say so that the next answer is right.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Stopping the sound and undoing an action are two different things.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

In the middle case nobody knows whether the booking exists. Let the request finish, for example
with `asyncio.shield`, and look at the result before you do anything else.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

In the last case the table is booked for eight, whatever the caller heard. The history needs the
shortened sentence *and* the tool's full result, or the model will book a second table.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. Why does stopping the model have almost no effect on what you hear?
2. In which order are the token, the queue and the reply task dealt with, and what goes wrong if you
   swap the first two?
3. Where do most of the milliseconds between your first sound and the bot's silence come from?
4. What are written, sent and heard, and which one belongs in the history?
5. Why does the estimate count sentence by sentence and not over the whole reply?
6. The last word of an answer has been made and sent, and the caller says "stop" two seconds later.
   How does EasyCat know that there is still something to stop, on your own sound card and on a
   phone line?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 9 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Complete the Build phase review](../PROGRESS.md#build-phase-review)
- [Continue to Chapter 10 — Cleaning the Signal →](../10-cleaning-signal/)
<!-- END auto:exercise-completion -->
