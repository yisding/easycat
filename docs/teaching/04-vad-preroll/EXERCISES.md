# Chapter 4 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 5 — The Blocking Agent →](../05-blocking-agent/)
<!-- END auto:navigation -->

Tasks 1 to 4 need no microphone and no keys.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Choose a stop wait for two products

**Task.** A sentence with a 450 ms pause in it should stay in one piece. How short can the stop wait
be? Write down a guess, then search for the answer:

```bash
uv run python docs/teaching/04-vad-preroll/vad_trace.py pause --end-silence-ms 300
```

Try other values until you have the smallest one that gives a single turn. Then choose a stop wait
for each of these and defend it in one sentence:

- a drive-through where people order one item at a time
- a support line where callers read order numbers from a letter

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Do not expect exactly 450. The VAD decides in steps of 32 ms, and its score stays high for two or
three windows after the sound has stopped, so it sees a shorter pause than you do. The answer lies
between 380 and 390.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The middle column is what every caller pays on every turn, also when there was no pause at all.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The support line needs more patience, and even 800 ms will not survive somebody looking for a
letter. No single value is right for "yes" and for an order number, which is why chapter 8 looks at
more than the silence.

</details>
<!-- END auto:exercise-hints -->

## 2. Move the start wait and rescue the syllable

**Task.** Suppose coughs keep starting turns, so you raise the start wait to 400 ms. With the
current 460 ms of pre-roll, does STT still hear the whole "hello"? Predict the two columns, then
run:

```bash
uv run python docs/teaching/04-vad-preroll/vad_trace.py preroll --start-gate-ms 400
```

How large should the pre-roll be now? What else did you make worse?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The VAD is sure later, so more of the word lies in the past.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The pre-roll has to cover the start wait, one 32 ms window, and a margin for a soft beginning.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

460 ms now loses the first 40 ms, and 600 ms saves everything. Short answers such as "no" and "yes"
disappear, and once the bot can be interrupted, it takes 150 ms longer to notice.

</details>
<!-- END auto:exercise-hints -->

## 3. Follow the word through the strip

**Task.** Run `preroll_probe.py`. One character is 20 ms.

```bash
uv run python docs/teaching/04-vad-preroll/preroll_probe.py
```

Without counting on the screen first, work out how many characters are missing in the `no_preroll`
row and in the `300_ms` row. Then explain why the `no_preroll` row does not begin at the character
after the VAD became sure, but at that character itself.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

`vad_sure_after_ms` tells you when the VAD became sure, counted from the start of the word.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The chunk that made the VAD sure is handed over live, straight after the pre-roll. Look at the last
lines of `MiniTurnDetector.frames`: the event is handled before the chunk is.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

360 ms is 18 characters, and the 18th is live, so 17 are lost. 300 ms of pre-roll brings back 15 of
them, so 2 are still missing.

</details>
<!-- END auto:exercise-hints -->

## 4. Find the five states

**Task.** Open `src/easycat/session/turn_manager.py` and find `TurnManagerState`. For the sentence "the
capital of France is... uh... Paris", write down the states EasyCat goes through if the pause is 200
ms and if it is two seconds. EasyCat writes every change to its journal as a `turn_state_changed`
record that says why it happened. Search the file for `speech_resumed` and `silence_timeout`, and
add the reason to each of your steps.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Both start with `IDLE` and `USER_SPEAKING`.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

"Stopped" moves the turn to `USER_PAUSED`. Only the timer or new speech can move it on.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

200 ms: `USER_SPEAKING`, `USER_PAUSED`, back to `USER_SPEAKING` with the reason `speech_resumed`,
`USER_PAUSED`, and `PROCESSING` with `silence_timeout` (or `punctuated_silence_timeout` if the final
ended in a full stop). Two seconds: the first pause already ends in `PROCESSING`, and "Paris"
interrupts a bot that is answering half a question. The journal calls that `barge_in`.

</details>
<!-- END auto:exercise-hints -->

## 5. Hear the missing syllable

**Task.** Run `main.py` and `main.py --no-preroll`, and say the same five short sentences to both.
Include a few that start softly: "Hello there", "Sure, go ahead", "Four apples". Predict which first
words will suffer. The parrot repeats what STT understood, so you can hear the result.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Pick words that would change the meaning if their first sound went missing.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Some sentences will come out right without pre-roll. STT guesses a missing sound from the rest of
the sentence, and it is good at it.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Expect about a third of a second to go missing. That is most of a short first word, so "Sure, go
ahead" may come back as "go ahead". The rest of the sentence is the same in both runs.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. What two questions does this chapter keep apart, and which one does a VAD answer?
2. Why is a loudness limit wrong for a fan and for a quiet speaker at the same time?
3. The VAD was 99 percent sure about a short "no", and nothing happened. What stopped it?
4. A colleague sets the pre-roll to 250 ms "because the start wait is 250 ms". What will they lose,
   and why?
5. Raising the stop wait from 200 to 500 ms fixes one thing and costs another. What are they?
6. What can still start a turn by mistake when the VAD works perfectly?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 4 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 5 — The Blocking Agent →](../05-blocking-agent/)
<!-- END auto:exercise-completion -->
