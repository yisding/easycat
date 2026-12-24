# Chapter 8 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 9 — Interruption / Barge-in →](../09-interruption/)
<!-- END auto:navigation -->

Tasks 1, 2 and 5 need no microphone and no keys. Task 3 needs only a microphone.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Turn the threshold

**Task.** In the chapter, "done" means a probability above 0.5. Look at the twelve utterances and
their probabilities in `sample_pauses.json`. For a threshold of 0.3 and one of 0.85, write down
which verdicts change, and which of the two mistakes becomes more frequent.

Then let the script work it out:

```bash
uv run python docs/teaching/08-smart-turn/threshold_sweep.py --sample --candidate 0.3
uv run python docs/teaching/08-smart-turn/threshold_sweep.py --sample --candidate 0.85
```

A `false_positive` is a "done" that was wrong. A `false_negative` is a "not done" that was wrong.
Which threshold would you choose for a line where people read out addresses?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

A lower threshold accepts more pauses as endings. It can only add false positives and remove
false negatives.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

At 0.3 two verdicts change. "I think so" (0.38) is now answered quickly, which is right. "I need
milk, eggs" (0.44) is now cut off, which is wrong.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

At 0.85 the address is no longer cut off, and "Yes." (0.72) has to wait a full second.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

For addresses, prefer the higher one. Cutting someone off costs them the whole address again, and
a late "yes" costs one second. Twelve invented examples are enough to see the trade, and far too few
to choose a number for a real product.

</details>
<!-- END auto:exercise-hints -->

## 2. When does it pay?

**Task.** Now with EasyCat's numbers. The voice detector reports a pause after about 190 ms
([chapter 4](../04-vad-preroll/)) and the model needs 40. "Done" ends the turn at once, and "not
done" waits for `end_of_turn_silence_ms` more. Without smart-turn, a turn ends 190 ms plus
`end_of_turn_silence_ms` after the last sound.

Which share of the endings must the model recognise for smart-turn to be faster on average, if
`end_of_turn_silence_ms` is 500 in both cases? And if you raise it to 1,500 only for the bot with
smart-turn?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Call the share `a`. With smart-turn the average wait is `a` x 230 + (1 - `a`) x (230 + the silence
setting).

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The silence rule alone takes 690 ms. With 500 ms, the model's misses take 730.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

In the first case, recognising 8% of the endings is enough. A miss costs only the 40 ms that the
model needed.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

In the second case a miss takes 1,730 ms, and the point is at about 69%. If the model recognises
90%, the average is 380 ms, a little more than half of the 690 you started with, and people get more
than a second to think.

</details>
<!-- END auto:exercise-hints -->

## 3. Catch it being wrong

**Task.** Run `listen.py` and find three things that it judges wrongly, at least one in each
direction. Try short answers, lists, addresses, spelling your name, trailing off, and a language
other than English if you speak one.

```bash
uv run python docs/teaching/08-smart-turn/listen.py
```

Say each one three times. Does the probability stay the same? Then add your findings to
`sample_pauses.json`, with the pause you made and the probability you saw, and print the table from
the chapter again.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

For a wrong "done", say something that could stand alone and is not over: "I'd like a pizza...
with mushrooms."

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

For a wrong "not done", answer with less than a sentence, or trail off: "well, I suppose..."

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

`pause_ms` is `null` for an utterance that was finished. Measure your pause by counting "one
Mississippi", which is close enough here.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

If the probability is about the same each time, another threshold can fix this case, and may break
others. If it jumps from one side to the other, no threshold will get it right every time.

</details>
<!-- END auto:exercise-hints -->

## 4. Hear the difference, then measure it

**Task.** Run `main.py --backend vad` and ask five short questions. Do the same with
`--backend smart`. Before you look at the printed numbers, write down which of the two gaps will
differ, the turn gap or the voice-to-voice gap, and by how much.

Now ask one question with a pause of about a second in the middle, on both backends.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Where does each gap start? The choice of backend decides when the turn ends, and the final
transcript comes after that.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The voice-to-voice gap should shrink by about 560 ms on turns that the model gets right. The turn
gap should stay about the same, apart from the usual variation of the services.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The `turn.endpoint_commit` records in the bundle split each wait into the silence, the model and
the safety net.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

At one second, both backends may cut you off. The silence rule gives up after 800 ms, and
smart-turn's safety net after about the same time, because the voice detector needs 250 ms to notice
that you are back.

</details>
<!-- END auto:exercise-hints -->

## 5. Be patient at the right moment

**Task.** Your bot asks "What's your card number?" and the caller reads sixteen digits from a card,
in groups of four, with a second between them. Work out what happens with this chapter's settings.

Then plan a change that is patient here and quick everywhere else. Which value in
`MiniTurnDetector` would you change, who changes it, and when does it go back?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

A pause of one second is longer than the 790 ms that the detector forgives, even when the model
says "not done" every time. The caller gets interrupted after every group.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

`fallback_ms` is the safety net. Three seconds would be enough here.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The detector cannot know what the bot has just asked. The part that produces the reply knows, so
it has to tell the detector, and set the value back after the next turn.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

There is a second way: ask for less. "What are the first four digits?" makes every turn short. It
works on the phone too, where you can't see that somebody is still reading.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. What are the two mistakes of endpointing, and why does a longer silence wait only trade one for
   the other?
2. What does smart-turn receive, and what does it return?
3. Why is the voice detector still needed?
4. In which case is this bot slower than the plain 800 ms rule, and by how much?
5. Which gap shows the gain from this chapter, and why does the other one not?
6. The model says "not done", and you go on 900 ms after your last sound. The safety net would have
   waited until 1,040. Why does it still become two turns?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 8 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 9 — Interruption / Barge-in →](../09-interruption/)
<!-- END auto:exercise-completion -->
