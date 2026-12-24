# Chapter 1 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 2 — Transcribe →](../02-transcribe/)
<!-- END auto:navigation -->

Exercises 2 and 3 need no microphone.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Find the delay you can live with

Run `main.py --delay-ms N` for several values of `N`, with headphones. Find two numbers for
yourself: the smallest delay at which you notice that there are two sounds, and the smallest at
which it disturbs your speaking. Add about 80 ms to each, for the chunk and the queue the script
already has.

Then count from one to twenty at 0 ms and at 500 ms and time both. What does the delay do to you?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Start at 0 and double: 0, 50, 100, 200, 400, 800.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

A short clap or "tock" separates earlier than a long vowel, because its copy is not covered by the
   sound that is still going on.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Most people slow down at 500 ms, as if they were waiting for the echo to finish. Callers do the same
   when a bot is slow: they start to talk over it, repeat themselves, or stop.

</details>
<!-- END auto:exercise-hints -->

## 2. Predict the overflow

The microphone delivers 50 chunks a second. Suppose your code takes 200 ms for each chunk because
of an `await` on a slow service, and the inbound queue holds 200 chunks.

1. After how many seconds is the first microphone chunk dropped?
2. What does the echo sound like before that moment, and what after it?
3. Would a queue ten times as long solve the problem?

Work it out on paper. If you have a microphone, check yourself with `await asyncio.sleep(0.2)` in
the loop of `echo()` and watch for the first `queue full` warning.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

At 200 ms per chunk your code handles 5 chunks a second. The queue gains the difference.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

It gains 45 chunks a second and holds 200, so it is full after about 4.4 seconds.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The speaker gets 20 ms of sound every 200 ms the whole time, so you hear short clicks of your own
   voice with silence between them. Overflow does not change that sound. It changes which audio is
   missing.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

A longer queue moves the first drop to 44 seconds and makes everything 10 times as late. A queue
   helps when you are late now and then. If you are too slow on average, only faster code or less work
   helps.

</details>
<!-- END auto:exercise-hints -->

## 3. Choose the jitter buffer

In `buffer_probe.py`, `LATE_BY_MS` says how late each chunk arrives. Change the `35` to `75`, as if
the connection had a worse moment. Predict how many gaps the runs with 1, 2, 3 and 6 chunks have
now, and how far behind each ends. Then run it.

Now you are choosing for a phone call. Would you rather have the 3-chunk or the 6-chunk player?
What if you were streaming a podcast?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

With nothing in reserve, a chunk that is 75 ms late misses three or four 20 ms ticks. The chunks
   behind it cannot overtake it, so they are late too.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

A player with a reserve of three chunks survives lateness up to 50 ms. Compare that with the largest
   number in the list.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The players that wait for 1, 2 and 3 chunks have 4, 3 and 2 gaps, and all three end 90 ms behind.
   The 6-chunk player has none and stays 110 ms behind. The bunch that is 48 ms late does no harm in any
   run: the earlier gaps have already left enough audio in line.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

In a call, every millisecond of reserve is added to every answer, so an occasional gap is often the
   better deal. A podcast listener notices gaps and never notices that it started two seconds late.

</details>
<!-- END auto:exercise-hints -->

## Bonus — sweep a real queue

Add `time.sleep(1)` to `echo()` so that it runs once, when `accepted == 100`. Predict the numbers
the script prints before and after. Then do the same with 5 seconds and look for the warning.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Two seconds into the run, 100 chunks have been accepted and the queue holds 60 ms.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

During the one-second pause 50 chunks pile up. Afterwards the script prints about 1,000 ms, and it
   stays there for as long as the script runs.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

After 5 seconds of blocking, 200 of the 250 chunks fit. The script prints about 4,000 ms, and you
   get 50 warnings, one for each lost chunk.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. Why do the microphone and the speaker get a thread of their own instead of running on the event
   loop?
2. A player starts at once and another waits for three chunks. Both end up equally late. Where did
   the first one lose its time?
3. Your code blocks for one second, once. Why is the echo still one second late a minute later?
4. `send_audio()` has returned `True` for a whole 8-second reply. What has the listener heard by
   then?
5. What decides whether the sound between a speaker and a microphone dies away or howls?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 1 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 2 — Transcribe →](../02-transcribe/)
<!-- END auto:exercise-completion -->
