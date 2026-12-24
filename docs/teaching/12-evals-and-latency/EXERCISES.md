# Chapter 12 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 13 — Swap Providers AND Transports →](../13-swap-providers-and-transports/)
<!-- END auto:navigation -->

Everything here runs from the checked-in recordings. Only exercise 5 needs a key, and only exercise 6 needs
a microphone.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Which part, and what would you do about it?

**Task.** Run the budget over all eight turns:

```bash
uv run python docs/teaching/12-evals-and-latency/latency_budget.py \
    docs/teaching/12-evals-and-latency/bundles/*.bundle
```

Three turns are over the total. For each one, name the part you would work on first, one change you would
try, and what that change could cost you. Do not build anything.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

`turn_02_slow_agent` is the clear one. 2,100 ms to the first word is the model or something that runs
   before it: a long prompt, a cold connection, a lookup that the agent does before it says anything.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

In `turn_05_medium` two parts are over, by 50 and by 10 ms. One such turn proves nothing. What would you
   want to see before you changed something?

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

`tools_01_weather` looks things up, and it already says "Let me check" first. Its first word is late all
the same, so the model is the place to look. Every change costs something: a faster model may answer worse,
and a shorter wait cuts more people off.

</details>
<!-- END auto:exercise-hints -->

## 2. Take 300 ms off the wait, on paper

**Task.** Somebody proposes to shorten EasyCat's end-of-turn wait from 500 to 200 ms, for every turn. Take
the table that `evals.py` prints and work out the new P50 and P95 by hand. Then go through the eight turns
and say which ones would have become worse conversations.

Would you make the change?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Four turns waited 501 ms. The other four already ended after 201, because their transcript came with a
   full stop or a question mark. Only the first group changes.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Sorted again, the totals are 781, 841, 851, 901, 1001, 1111, 1361 and 2551. P50 is 951 ms, 225 less than
   before. P95 is still 2,551, since the slowest turn was never waiting.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

`turn_07_cut_off` was already cut off at 500 ms. With 200 ms, almost everyone who pauses in the middle of a
sentence joins them. The VAD needs 250 ms of speech to be sure that somebody has gone on, and by then the
turn is over. None of these eight recordings can tell you how many people that would be.

</details>
<!-- END auto:exercise-hints -->

## 3. Make a slow bot fail a test

**Task.** Write a pytest test that loads the eight turns, computes each caller's wait with `split_the_wait`,
and fails when P95 is over 1,400 ms. Use `assert_latency` from `easycat.debug.testing`. Put it in
`.easycat/test_wait.py` and run it with `uv run pytest .easycat/test_wait.py`.

What does the failure message tell you? Then explain what this test would *not* notice if you replaced the
model tomorrow.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

`assert_latency` takes a list of milliseconds, `max_ms=` and `percentile="p95"`. To import from the
   chapter's folder, add it to `sys.path` first.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

It should fail: `latency p95 2551.0 ms exceeds budget 1400.0 ms (samples=8, ...)`. The limit is
   exceeded by one turn, and the message gives you the sample count to judge that by.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The recordings stay the same whatever you do to the bot. To notice a slower model, the test has to ask the
   model again. `run_text_turn` returns a result that `assert_latency` accepts as it is.

</details>
<!-- END auto:exercise-hints -->

## 4. One bot wins on speed, the other on manners

**Task.** You can ship one of these. Both were measured on the same 400 calls:

| | Bot A | Bot B |
|---|---:|---:|
| wait, P50 | 900 ms | 1,250 ms |
| wait, P95 | 1,400 ms | 1,900 ms |
| replies that came too early | 9% | 3% |
| interruptions, precision | 0.55 | 0.92 |
| interruptions, recall | 0.95 | 0.70 |

Choose for each of these, and give the reason in one sentence:

- a warehouse, where workers call out short commands over machine noise,
- a pharmacy line, where the bot reads out how to take a medicine and older callers read back a number.

Work out F1 for both bots before you decide. Did it help?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

F1 is also 2 · precision · recall / (precision + recall). That gives about 0.70 for A and 0.80 for B.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

In the pharmacy, precision keeps the instructions from being cut short by a cough, and a caller who is
   reading out digits pauses often. B looks right.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The warehouse is harder than it looks. Short commands reward A's speed, and machine noise punishes its
   precision of 0.55. A good answer says what you would change in A first, or how you would press a button
   instead of listening all the time.

</details>
<!-- END auto:exercise-hints -->

## 5. Let the judge see what was really said (needs a key)

**Task.** The judge gives `turn_05_medium` a good score, because it reads the misheard "silk" as the
question. Copy `llm_judge.py` to `.easycat/`, give it the words that the user really said, and add a fourth
question to the rubric: did the bot do what the user wanted?

Before you run it, grade the eight turns yourself on your new question. Where do you and the judge disagree?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Add a line such as `The user really said: ...` to the transcript. The text is in `ground_truth.csv`, in
   the row of the same bundle.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

A new question needs two changes: the text of `RUBRIC`, and `SCORE_KEYS`, which decides what is checked and
   printed.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Look at `turn_07_cut_off` too. By the text alone, "that number looks too short" is a sensible reply to
   half a number. Would your question catch it?

</details>
<!-- END auto:exercise-hints -->

## 6. (Bonus) Measure your own bot

**Task.** Record twenty turns with a bot of your own, label them, and run `evals.py` on them. Include some
that should be hard: a whisper, fast speech, a television, a pause in the middle of a phone number, and a
real interruption.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

`EasyConfig(record_to="runs")` writes one bundle for each session.
   `uv run easycat bundles show PATH` lists its turns, and
   `uv run easycat journal promote PATH TURN_ID --out turns/call_1.bundle` cuts one out.
   `evals.py` wants exactly that: one turn in each file.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Type in the labels while you listen to the call, not from the transcript. Otherwise you will read "silk"
   and believe it.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

If the error rate is high although the calls went fine, look at the lines it prints. It is often spelling:
   "5" and "five", "ok" and "okay". Improve `normalise`, and write down that you did.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. A dashboard says 700 ms and callers say the bot is slow. How can both be right?
2. Why does P95 tell you nothing new with eight turns, and roughly how many would you want?
3. "The parts have a P95 of 500, 700 and 300 ms, so the turn has a P95 of 1,500." What is wrong with that?
4. The user says "call me at five one two" and the bot hears "call me at nine one two". What is the word
   error rate, and why does that number miss the point?
5. What does a false positive sound like to a caller, and what does a false negative sound like? Which of the
   two leaves no trace in the journal?
6. The wait got shorter this month. Which other number do you look at before you celebrate?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 12 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Complete the Operate phase review](../PROGRESS.md#operate-phase-review)
- [Continue to Chapter 13 — Swap Providers AND Transports →](../13-swap-providers-and-transports/)
<!-- END auto:exercise-completion -->
