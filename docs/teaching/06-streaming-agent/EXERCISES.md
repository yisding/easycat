# Chapter 6 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 7 — Tools, Mid-stream →](../07-tools/)
<!-- END auto:navigation -->

Tasks 1 to 3 need no microphone and no keys. They all use `overlap_probe.py`.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Which replies gain anything?

**Task.** Here are four replies. For each one, decide whether speaking it sentence by sentence starts
sooner than speaking it whole, and by roughly how much. The fake model needs 400 ms to start and 20
ms per token. A token is a word or a punctuation mark.

```text
a.  No.
b.  It opens at nine and closes at six. On Sundays it is closed.
c.  Let me see. The museum is on the corner of the old market square, right behind the
    cathedral, and it opens at nine.
d.  You can take the number four tram from the station and get off at the third stop, which
    is right in front of the museum
```

Which of them, if any, has a hole after its first sentence? Write your answers down, then put the
four replies into `REPLIES` near the top of `overlap_probe.py` and run it.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The time saved is the number of tokens that come after the first sentence, times 20 ms.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

For the hole, compare two times: how long the first sentence takes to say, at 15 characters a
second, and how long the next piece takes to arrive.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The savings are 0, 120, 460 and 0 ms. "Let me see." lasts 730 ms, and the next piece is there
after 490, so there is no hole. Reply d has no full stop at all. The splitter never finds a
sentence, and the text goes out when the model stops.

</details>
<!-- END auto:exercise-hints -->

## 2. Buy one faster thing

**Task.** You have money for one improvement: a model that writes four times as fast, a voice that
starts in 100 ms instead of 250, or a model that starts in 200 ms instead of 400. Which one helps
chapter 5's bot most on the five-sentence reply, and which one helps this chapter's bot most?

Predict first. Then change `TOKEN_MS`, `TTS_FIRST_AUDIO_MS` and `FIRST_TOKEN_MS` in the probe, one
at a time.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Write down the formula from the chapter twice, once with 49 tokens and once with 11, and see
which term is biggest in each.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

For the whole reply, writing speed wins by a wide margin: 1,630 ms becomes 895.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

By sentence, the order turns around. Writing speed takes 870 ms to 705, the faster voice takes it
to 720, and the faster start takes it to 670. When you compare models for a streaming bot, look
at the time to first token before you look at tokens per second.

</details>
<!-- END auto:exercise-hints -->

## 3. Repair "Sure!", then repair the long sentence

**Task.** Both changes go into the loop of `stream_sentences_to_tts` in `main.py`. The probe calls
that function, so you can try them without a key.

First, get rid of the hole after "Sure!". Only hand over a piece when it has at least 12 characters,
and otherwise keep it in the buffer until more has arrived. What does the first-audio time of the
tiny opener become? Would a user prefer it?

Then undo that and try the other direction: allow the *first* piece to end at a comma. EasyCat has a
function for this:

```python
from easycat.text.sentences import split_first_clause
```

It takes and returns the same things as `split_at_sentence_boundaries`. Predict the four first-audio
times before you run the probe.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

For the first change, don't overwrite `buffer` until you know that you will use `ready`.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The hole is gone and the first sound comes at 1,170 ms instead of 690. "Sure! The capital of
France is Paris, which sits..." goes to the voice as one long piece.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

For the second change, remember whether a piece has been queued yet, and use
`split_first_clause` only until then.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

The long sentence now starts at 790 ms instead of 1,130. The tiny opener starts at 830,
without a hole. `split_first_clause` skips a clause of fewer than 12 characters, so its first
piece is "Sure! The capital of France is Paris,". The other two replies are unchanged, because
they have no comma in the first sentence.

</details>
<!-- END auto:exercise-hints -->

## 4. Get the asterisks spoken

**Task.** In `main.py`, change the system prompt to "Answer in bold, with a bulleted list." and ask
for three things to pack for a rainy day. What does `strip_markdown` catch, and what gets through?
Try to find a question that makes the voice say an asterisk. Then take the call to `strip_markdown`
out and listen again.

Finally, write a prompt that makes the function unnecessary.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The `agent.sentence` records in the bundle hold the exact text that went to the voice.
`load_bundle(PATH).records()` from `easycat.testing.turns` gives you all records as dictionaries.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Look for bold text that contains a full stop. The two halves are cleaned separately, and neither
half has a pair of asterisks to remove.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Clean text can still be bad speech. A list of seven items without its bullets is still seven
items that nobody will remember. Ask for "one or two spoken sentences" rather than "no markdown".

</details>
<!-- END auto:exercise-hints -->

## 5. Measure the real thing

**Task.** Ask `main.py` the rainbow question three times and the capital of France three times. Stop
it, and run `measure_start.py` on the bundle, once with `--draw`.

Before you look, write down which question will have a positive
`first_audio_before_model_done_ms`. Then find your slowest first audio and say which of the three
parts of the formula caused it.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Compare the middle one of the three runs, since any single request can be unusually slow.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

`stt_final_to_first_token_ms` is the first part. `first_token_to_first_audio_ms` is the other two
together. A long first sentence and a slow voice look the same there, so check the text.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

A negative overlap is normal for the short answer: the model had finished before the voice
started.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. Which part of the wait does streaming shorten, and which parts does it leave alone?
2. Why does "The capital of France is Paris." not start any sooner in this chapter?
3. What has to happen for the listener to hear a hole between two sentences?
4. Why not send every word to the voice as soon as it is written?
5. Why can the splitter not decide about `It costs $3.` until the next token arrives?
6. The model's connection breaks after two sentences. What would the drain do without the
   `TaskGroup`?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 6 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 7 — Tools, Mid-stream →](../07-tools/)
<!-- END auto:exercise-completion -->
