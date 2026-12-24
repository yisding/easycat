# Chapter 2 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 3 — Parrot, the Naive Way →](../03-parrot-naive/)
<!-- END auto:navigation -->

Exercise 4 needs neither a microphone nor a key. Exercise 1 needs only a microphone.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Look at your own voice

Draw two seconds of your voice:

```bash
uv run python docs/teaching/02-transcribe/sound_picture.py --record
```

Say "see", wait a moment, then "saw". Before you look, predict where the "s" of each word will be,
and what differs between the two vowels. Then record "sixty" and "sixteen" and look for the
difference that a recognizer has to work with.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The hiss of the "s" belongs in the top rows. Both words should start with the same patch.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The vowel of "see" has energy in one low band and again well above 1,900 Hz, with less in between. The
   vowel of "saw" stays in the lower rows.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

"Sixty" and "sixteen" start alike. The ends differ in length and in a faint hum for the "n" in the lowest
   rows. On a noisy line that is little to go by, and it is why careful bots read numbers back.

</details>
<!-- END auto:exercise-hints -->

## 2. Catch it changing its mind

Run `streaming.py --provider deepgram` and say a sentence in which a word becomes clear only later,
for example "I need a pair of shoes" and "I need a pear and an apple". Predict which word will
change and what will make it change. Read the partials, then run the same two sentences with the
default provider.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Compare the same position in one partial and the next. Capital letters and punctuation also change, but
   that is formatting.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

"Pair of" and "pear and" sound the same up to the next word. Only the neighbour decides, so any change
   comes after the word has already been on the screen.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The default provider sends its partials as additions to what it has already sent, so earlier words stay.
   It avoids the flicker, and a wrong first guess can then only be corrected in the final.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

If nothing changes, the recognizer waited long enough before it showed you the word. That is a good
   result, and it costs a little time.

</details>
<!-- END auto:exercise-hints -->

## 3. Take away the help from language

Say these three with any provider, twice each, and compare the transcripts with what you said:

1. "Can you tell me what time you close on Sundays?"
2. "My name is ..." with an unusual surname.
3. "My code is B, D, seven, P, T, two, V."

Rank them by how well you expect them to work before you run them. What would you add to a bot that
has to take down a booking code?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Ask how much of each sentence you could guess with one word covered up.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The letters B, D, P, T and V share the same vowel. They differ only in a short stretch at the start.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Useful measures: read the code back and ask for confirmation, ask for a spelling alphabet ("B as in
   Bravo"), check the result against the codes that exist, or take digits from the phone's keypad.

</details>
<!-- END auto:exercise-hints -->

## 4. Move the end of the turn

Edit `SCRIPT` in `partial_policy_probe.py`. Predict each result before you run it.

1. Something decides too early: add another `(3000, END_OF_TURN)` between the first final and the
   next partial, and keep the one at the end. What does the agent get now?
2. Undo that. Now the caller corrects himself: change the last final to `"no, sorry, fifteen."`.
   Which of the three ways of acting can still do the right thing?
3. What would you lose if you set the end of the turn a full two seconds after the last final?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Follow `settled` in `requests_sent()`. It is emptied at every end of turn.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

With the early decision the agent gets two requests, "Set a timer for fifty minutes" and "and call it
   pasta.", just as if you had acted on finals. An early end of turn cuts the caller off, and no recognizer
   can repair that.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

In the second case the agent receives "Set a timer for fifty minutes no, sorry, fifteen." at the end of the
   turn and can understand it. The two early ways of acting have already started a timer.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

In the third case the text is no better than before, and the caller waits two seconds in silence for every
   answer.

</details>
<!-- END auto:exercise-hints -->

## 5. Read a bundle in two ways

Take a bundle from one of your runs and collect the partials twice:

```python
from easycat.testing.turns import load_bundle

b = load_bundle("docs/teaching/02-transcribe/runs/<file>.bundle")

# Way 1: go through everything
linear = [r for r in b.records() if r["name"] == "stt.partial"]

# Way 2: ask for one stage first
structured = [r for r in b.filter_by_stage("stt") if r["name"] == "stt.partial"]

assert [r["sequence"] for r in linear] == [r["sequence"] for r in structured]
for r in structured:
    print(r["sequence"], r["data"]["offset_ms"], r["data"]["text"])
```

Then use the records, without looking at the terminal output, to answer: how long after the
microphone opened did the first text arrive, and how many words changed between the last partial
and the final? When would you prefer the second way?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

`offset_ms` counts from the moment the microphone opened, so the first partial already has the answer.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Here both ways return the same records. In a full voice agent a journal also holds audio, agent and voice
   records, often thousands. Then you want to narrow down first.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

`load_bundle()` returns a `RunBundle`, and its records are plain dictionaries. The journal of a running
   session gives you a typed `JournalRecord` for each entry instead. Chapter 11 uses both.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. Why does a recognizer look at 25 ms of sound at a time instead of at single samples?
2. Why are the mistakes of a speech recognizer usually sensible sentences, and why do surnames and
   codes go wrong more often than everyday phrases?
3. A new partial arrives, and then a final. What do you do with the text you already have in each
   case?
4. You have just received a final. Why is it too early to conclude that the caller has finished?
5. From which moment do you measure how long a caller waits, and why not from the moment the
   request was sent?
6. A caller speaks for 20 seconds. Why is the wait after that about the same as after 2 seconds
   when you stream, and longer when you upload the recording?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 2 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 3 — Parrot, the Naive Way →](../03-parrot-naive/)
<!-- END auto:exercise-completion -->
