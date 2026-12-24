# Chapter 5 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 6 — Streaming Agent + Sentence TTS →](../06-streaming-agent/)
<!-- END auto:navigation -->

Tasks 2 and 3 need no microphone and no keys.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Change one thing at a time

**Task.** Ask the same question every time: "How does a rainbow form? Explain it to a ten-year-old."
Ask it three times for each row, and write down the middle value of each bar in the waterfall.

| Change | end silence, then STT | LLM, whole answer | TTS, first sound |
|---|---|---|---|
| nothing | | | |
| the prompt from "Write for the ear" | | | |
| add "Explain in detail, in at least 150 words." to the prompt | | | |
| `END_SILENCE_MS = 200` | | | |

Before each row, predict which bar will move and which will stay. Undo each change before you make
the next.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

A prompt can change how long the answer is. It has hardly any effect on the end silence or on how
fast the voice starts.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Ask three times because a single LLM call can be several times slower than usual for no visible
reason. The middle value of three is much steadier than any one of them.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The 200 ms row looks like a clear win. Say "the capital of France is... uh... Paris" to it before
you decide.

</details>
<!-- END auto:exercise-hints -->

## 2. Work it out on paper

**Task.** Your model starts after 400 ms and writes 50 tokens a second. Without running anything,
work out how long the LLM bar is for a reply of 10 tokens and for one of 150. Then do both again for
a model that starts after 400 ms and writes 200 tokens a second.

Now suppose the bot could start speaking after the first 15 tokens. Which of the two models would
the user prefer, and by how much?

Check yourself with the probe. The number after `--draw` is the length of the reply, and the speed
is `TOKENS_PER_S` near the top of the file:

```bash
uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py --draw 10
uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py --draw 150
```

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Time to first token plus tokens divided by speed. Mind the units.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The slower model: 600 ms and 3,400 ms. The faster one: 450 ms and 1,150 ms.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

After 15 tokens they stand at 700 ms and 475 ms. Four times the speed has shrunk from 2,250 ms of
advantage to 225, because the user no longer waits for the end. This is the whole idea of chapter 6.

</details>
<!-- END auto:exercise-hints -->

## 3. What survives six seconds?

**Task.** The bot is busy for 6 seconds: thinking, then making its speech. During exactly those 6
seconds a user says, at an even pace of one word every half second: "actually wait I meant the one
in Texas not the French one".

The transport's queue holds 4 seconds. Which words does the bot hear when it starts listening again?
What will it answer?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

When the queue is full, new sound is dropped. What is already in the queue stays.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

At two words a second, 4 seconds is 8 words.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The bot hears "actually wait I meant the one in Texas", and answers that, late. Now let the user
start with "not the French one". The part that matters is the part that gets lost.

</details>
<!-- END auto:exercise-hints -->

## 4. Talk while it thinks

**Task.** Run `main.py`. Ask for the capital of France, and as soon as you stop, say "sorry, I mean
Spain". Predict what you will hear, in order. Then try to stop a long answer by saying "stop".

In the file, find the line that keeps the bot from hearing you. What would have to happen at the
same time as that line for "stop" to work?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The loop in `collect_turns` waits for `run_turn` before it asks the microphone for the next chunk.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

If you spoke within the 500 ms stop wait, both sentences became one turn. Leave a slightly longer
gap. The second answer may sound lost, because the model sees only "sorry, I mean Spain" and not
the question before it.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Two things have to run side by side: something that reads the microphone, and something that
produces the reply. The first also needs a way to stop the second and to empty the speaker's queue.
Chapter 9 builds all three.

</details>
<!-- END auto:exercise-hints -->

## 5. Time somebody else's bot

**Task.** Open any voice assistant, record your test with a phone, and measure the voice-to-voice
gap for a yes-or-no question, a question with a long answer, and a question that needs a lookup.
Measure from the end of your last word to the start of its first one, in any audio editor.

What can you infer about how it is built, and what can you not know from outside?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

If a long answer starts as quickly as a short one, the assistant speaks before it has finished
writing.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

If the lookup begins with "let me check that", the first sound came early and the answer did not.
Note both times.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

You see only the total. You cannot tell a patient stop wait from a slow model without that system's
own records.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. What are the steps between your last sound and the bot's first, in order?
2. Which of them grows with the length of the answer in this chapter, and why only that one?
3. What is the difference between the voice-to-voice gap and the turn gap, and which one would you
   show to a customer?
4. Why does a longer conversation history make the first token later?
5. You speak while the bot is thinking. Where does the sound go, and what happens to it after 4
   seconds?
6. What are two reasons to ask the model for short spoken sentences?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 5 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 6 — Streaming Agent + Sentence TTS →](../06-streaming-agent/)
<!-- END auto:exercise-completion -->
