# Chapter 3 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 4 — VAD + Pre-roll →](../04-vad-preroll/)
<!-- END auto:navigation -->

Tasks 2, 3 and 4 need no microphone and no keys.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Look for your own number

**Task.** Set `SILENCE_TIMEOUT_S` near the top of `main.py` to `0.2`, `0.5`, `1.0` and `2.0` in
turn. At each setting, say these three things:

- "What time is it?"
- "Apples, bananas, pears."
- "The capital of France is... uh... Paris."

Predict the twelve results first. Then fill in a small table: for every combination, did the parrot
cut you off, say something twice, lose words, or keep you waiting?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

"What time is it?" is so short that it usually goes wrong in only two ways: said twice, or late. Which
settings make it which? (With 0.2 seconds it may also be cut in half, if a partial happens to arrive in
the middle.)

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

A list has a small pause after every item. That is long enough for 0.2 seconds, and often for 0.5.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

You will probably not find a row where all three sentences are good. If you do, ask somebody else to
say them. Your number fits your way of pausing.

</details>
<!-- END auto:exercise-hints -->

## 2. Find the broken moment in the recording

**Task.** Make a recording of the four failures and inspect the first one:

```bash
uv run python docs/teaching/03-parrot-naive/parrot_failures_probe.py --save
uv run python docs/teaching/03-parrot-naive/inspect_timeout.py \
  docs/teaching/03-parrot-naive/runs/ch03-case-1.bundle
```

If you have a bundle from a live run in which the parrot interrupted you, use its path instead.
Answer two questions from the output:

1. Which text started the timer, and how long after the parrot decided you were done did your next
   words arrive?
2. In a live run, `post_fire_consumer_gap_ms` is often larger than `post_fire_ingress_gap_ms`. What
   was the parrot doing in the time between them?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The record that started the timer is the latest `stt.partial` or `stt.final` before the
`parrot.fire` record. A final restarts the timer just as a partial does.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

`post_fire_ingress_gap_ms` is measured when the text *arrived* from STT. `post_fire_consumer_gap_ms`
is measured when the parrot's loop *read* it from the queue.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The difference is `consumer_backlog_ms`. The loop waits for `speak()` to return before it reads the
queue again, so your words sat there while the parrot was fetching its speech. In the replay
`speak()` takes no time, which is why the value is 0.

</details>
<!-- END auto:exercise-hints -->

## 3. Defeat a timeout with one pause

**Task.** Open `timeout_policy_probe.py` and find `TURNS`. A string is something a person says and a
number is a pause in milliseconds. Time yourself, or a friend, reading out a phone number and
answering "what would you like to eat?". Add those two turns with their real pauses. Predict the new
counts, then run it.

After that, add one turn that makes even the 1,500 ms row fail.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Your phone's voice recorder shows the pauses. You need only a rough length.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

A turn counts as cut short when the parrot speaks more than once during it.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

One pause longer than 1.5 seconds is enough. Think of "my order number is..." from somebody who
still has to find the letter.

</details>
<!-- END auto:exercise-hints -->

## 4. Repair what can be repaired

**Task.** Change `parrot_events` in `main.py` so that it ignores the text of partials and joins the
finals of a turn instead of keeping the newest. Before you run `parrot_failures_probe.py`, predict
for each of the four cases whether it is now fixed.

Then add a fifth case to `CASES` in the probe and predict that one too:

```python
"One long sentence, with a final in the middle.": [
    (1.0, PARTIAL, "I would like to"),
    (2.0, FINAL, "I would like to order a"),
    (3.0, PARTIAL, "large pizza with"),
    (4.0, FINAL, "large pizza with mushrooms"),
],
```

Put `main.py` back afterwards. Chapter 4 replaces this loop altogether.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Replace the line `last_text = event.text`. A final should be added to what is already there, and a
partial should leave it alone.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

This is enough:

   ```python
   if event.type == STTEventType.FINAL:
       last_text = f"{last_text} {event.text}".strip()
   ```

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

Cases 2, 3 and 4 now come out right. Case 1 is unchanged, because the pause is still longer than the
timer.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

The fifth case splits again. The speaker never stopped, but the final gave the timer something to
say and the next message was a second away. The text handling is correct now, and the timer is still
timing messages.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. What is endpointing, and why does a chat window not need it?
2. A TTS reply has a moment when the first sound arrives, a moment when the last sound arrives, and
   a moment when playback ends. Which one does the listener wait for, and why is the last one so
   much later than the second?
3. The parrot spoke in the middle of a sentence without any pause. How is that possible?
4. Why did saying "uh" not keep the parrot quiet?
5. What do you gain and what do you lose when you raise the timeout from 500 to 1,500 ms?
6. People often answer about 200 ms after a question ends. What does that say about how they know it
   is over?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 3 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 4 — VAD + Pre-roll →](../04-vad-preroll/)
<!-- END auto:exercise-completion -->
