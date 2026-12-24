# Chapter 0 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 1 — Echo →](../01-echo/)
<!-- END auto:navigation -->

Exercises 2, 3 and 4 need no microphone.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Take the hiss away, a little at a time

Record yourself reading "six fat fish, sold for fifty cents". In `main()`, replace the phone-line
playback with a loop that plays the recording at falling limits:

```python
for cutoff in (8_000, 4_000, 2_000, 1_000, 500):
    print(f"nothing above {cutoff} Hz")
    play_one_shot(keep_below(samples, cutoff))
```

Predict first: at which limit could "six" just as well have been "fix"? At which limit do you stop
understanding the sentence? Then record a list of single letters, "S, F, S, S, F", and play it to
someone who does not know the order. Compare how low you can go for the sentence and for the
letters.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The recording stops at 8,000 Hz already, so the first playback changes nothing. It is your
   reference.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

"S" and "F" differ almost only in their hiss. At 4,000 Hz most of that is gone.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

A sentence survives much lower limits than single letters do, because your brain fills in the
   missing consonants from the other words. Letters, names and codes have no other words to help.
   Speech recognizers have the same trouble, and you will meet it again in chapter 2.

</details>
<!-- END auto:exercise-hints -->

## 2. Hear the arithmetic

Save the checkpoint's signals as sound files. Turn your volume down first: the last one is loud.

```bash
uv run python docs/teaching/00-hello-audio/pcm_lab.py --write-wavs /tmp/pcm-lab
```

Before you open each file, write down what you expect from these pairs:

- `3-tone-6000hz.wav` and `3-tone-6000hz-every-second-sample.wav`
- `4-s-ah.wav` and `4-s-ah-on-the-phone.wav`
- `5-tone-right-rate.wav` and `5-tone-wrong-rate.wav`
- `6-one-byte-lost.wav`, which started as a clean 440 Hz tone

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

All seven are ordinary WAV files, so any audio player will do. Your player shows the length of each.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

For the first pair, compare the pitch. The second file should be silent if the conversion had been
   done properly, since 6,000 Hz does not fit into 8,000 samples a second.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The wrong-rate file holds the same bytes as the right-rate one. Only the number in the header
   differs, and that alone makes it longer and lower.

</details>
<!-- END auto:exercise-hints -->

## 3. Work out the bytes

No computer needed for these:

1. A transport hands you a chunk of 1,920 bytes and says it is 48,000 Hz, 16-bit, mono. How long is
   it? What if it was stereo all along?
2. You keep recordings of 1,000 phone calls of 5 minutes each. How much space do they take as 8-bit
   mu-law at 8,000 Hz? And as 16-bit PCM at 24,000 Hz?
3. A log says "received 45,000 bytes, played 1.4 s". The audio was supposed to be 24,000 Hz,
   16-bit, mono. At what rate was it really played, and what did it sound like?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Work out bytes per second first: rate × bytes per sample × channels. Then divide.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

Mono at 48,000 Hz is 96,000 bytes a second, so 1,920 bytes are 20 ms. In stereo each moment takes
   twice the bytes, so the same chunk covers only 10 ms.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The calls are 300,000 seconds: 2.4 GB as mu-law and 14.4 GB as PCM at 24,000 Hz. The extra 12 GB
   hold nothing the phone line did not already lose.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

45,000 bytes in 1.4 s are about 32,000 bytes a second, which is 16,000 Hz at 16 bits. It should
   have lasted 0.94 s, so it came out slow and deep.

</details>
<!-- END auto:exercise-hints -->

## 4. Predict the fake tone

In `pcm_lab.py`, find `high_tone = tone(6_000, peak=0.3)`. Predict which pitch you will hear after
skipping every second sample if you change 6,000 to 5,000, to 7,000, and to 3,000. Then try it. Can
you write the rule as a formula? Finally, try 9,000 and explain the result.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

After the skipping there are 8,000 samples a second, so nothing above 4,000 Hz can come out. The
   tone has to land somewhere below.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

5,000 lands at 3,000 and 7,000 at 1,000. The tone folds back at 4,000, like a sheet of paper. For
   anything from 4,000 to 8,000 the rule is 8,000 minus the pitch.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

3,000 fits, so it stays 3,000 and the filter leaves it alone as well.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

9,000 does not fit into the 16,000 samples a second the tone was made with. It folds once at 8,000
   and becomes 7,000 before you skip anything, and then folds again to 1,000. A filter in your program
   cannot help with the first fold: the sound card has to filter before it measures.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. How long is a 3,200-byte piece of 16,000 Hz, 16-bit, mono audio?
2. A recording peaks at 32,767 again and again. What does that sound like, and why does turning it
   down afterwards not repair it?
3. Why do people spell their names on the phone, and why does converting the call to 16,000 Hz not
   help the listener?
4. Why must the filter come before you drop samples, and what do you hear if you leave it out?
5. A bot's voice suddenly sounds slow and deep, and nothing in the log is an error. What do you
   check first?
6. Your chunks are 200 ms long. What does that cost before any other part of the system has done
   anything?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 0 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 1 — Echo →](../01-echo/)
<!-- END auto:exercise-completion -->
