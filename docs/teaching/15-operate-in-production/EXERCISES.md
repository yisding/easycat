# Chapter 15 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md)
<!-- END auto:navigation -->

Only the last part of exercise 3 needs an API key and a microphone.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. The same table, another cause

In the chapter's incident, caller A's second answer was slow because caller B stopped the event
loop. This time you cause a different incident with the same symptom.

In `incident.py`, first repair the order lookup:

```python
await asyncio.to_thread(time.sleep, 1.4)
```

Then make the *model* slow for one of caller A's questions. Add this just before the `yield`:

```python
if "close" in text:
    await asyncio.sleep(1.3)
```

Record it with `--name slow-model`. Before you look at it, predict for caller A: what does
`easycat latency` show for the second turn, and what does the search for a large `loop_lag_ms` find?
Then write down the order in which you would check things the next time somebody reports a slow
answer.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

The latency table is the same as in the chapter to within a few milliseconds. From one call's waits alone you cannot
   tell the two incidents apart.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The search finds nothing this time. The agent waited with `await`, so the loop was free and the heartbeat came on
   time.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

One possible order: is it true (`latency`), is it one call or many at the same moment, was the loop frozen
   (`loop_lag_ms`), and only then the model.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

Stalls shorter than a second can slip between two heartbeats. If many calls had a slow turn at the same moment, suspect
   the loop even without a lag in the journal.

</details>
<!-- END auto:exercise-hints -->

## 2. What the manager does when things go wrong

`manager_probe.py` runs a real `SessionManager` with sessions that fail in different ways. Answer
these first:

- Two callers arrive with the same key. Does the second session start?
- A session raises an exception while it starts. Can the next call use the key?
- The server shuts down, and one of two sessions fails to stop. Is the other one stopped? What
  happens to the key of the one that failed?

```bash
uv run python docs/teaching/15-operate-in-production/manager_probe.py
```

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Look at `duplicate_start_calls`. The manager refuses before it starts anything, so a duplicate never opens a
   connection to a provider.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

`failed_slot_released` belongs to the failed start. Nothing is running, so there is nothing to keep.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

In `stop_all`, the healthy session is stopped and its key is free, although the other one failed.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

The key of the failed stop stays taken: `failed_slot_retained`. That session may still hold a socket or a file.
   Forgetting it would hide the leak, and keeping it lets you try again.

</details>
<!-- END auto:exercise-hints -->

## 3. Hold a recorded call to a limit

Run `incident.py`, then gate caller A's bundle. The general form is
`uv run easycat latency PATH --json` with its output piped into the gate:

```bash
uv run easycat latency docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle --json \
  | uv run python docs/teaching/15-operate-in-production/latency_gate.py \
      --metric 'vad->tts' --percentile p95 --max-ms 1000 --min-samples 3
```

Predict the `reason` and the exit code for each of these, then try them:

- the command above
- the same with `--percentile p50`
- the same with `--min-samples 20`

Which of the three results would you want to stop a release? With a key and a microphone, record
about twenty turns with `main.py` (check the key with `uv run easycat doctor`) and choose a limit
from what you measure.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

`echo $?` right after the command prints the exit code of the gate.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The first fails with `over_budget`. The second passes, because the middle one of three turns was fine.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The third fails with `insufficient_samples`. The two failures ask for different reactions: repair the bot, or record
   more calls.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

Set the limit from your own measurements plus some room, for example the P95 of a good week plus a fifth. A limit that
   fails every second day will be switched off by the end of the month.

</details>
<!-- END auto:exercise-hints -->

## 4. After the crash

```bash
uv run python docs/teaching/15-operate-in-production/postmortem_probe.py
```

The probe holds a short text conversation with `debug="full"`, stops the session, and reads the
journal before and after. Find the evidence that nothing was lost, and explain the one extra record.

Now imagine that the process was killed in the middle of the conversation. What could you still read
with `debug="full"`, and what with `debug="light"`? Make a list of three questions about a call that
you could not answer in the second case, and decide which setting your own bot should run with.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

`records_preserved` compares the old records with the beginning of the new list. The extra one was written by the stop
   itself.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

`backend_after_stop` is a read-only journal. The session that wrote it is gone, and nobody can add to it.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

`"light"` keeps its records in the memory of the process, and that memory is gone. With `"full"` they are in a SQLite
   file, up to the last moments before the crash.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

There is a price: `"full"` also stores the caller's voice, on disk. Reread "Recordings of people" before you turn
   it on everywhere.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. In which three ways does a call differ from a web request, and what does each mean for a server?
2. A colleague adds a tool that uses a blocking database driver. Which callers notice, and what do
   they hear?
3. Why does a full server refuse the next caller instead of letting them wait?
4. You install a new version at noon. What has to happen to the calls that are running, and in which
   order do you close things?
5. Your dashboard shows that the P95 went up at 14:02. Where do you look next, and why can the
   dashboard not tell you more?
6. Which two settings decide whether you can find out tomorrow what happened in a call today, and
   what do they mean for the caller's privacy?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 15 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Complete the Ship phase review and finish the ladder](../PROGRESS.md#ship-phase-review-and-finish-the-ladder)
- [Return to the teaching ladder](../)
<!-- END auto:exercise-completion -->
