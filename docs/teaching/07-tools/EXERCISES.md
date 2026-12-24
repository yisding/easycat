# Chapter 7 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 8 — Smart-turn →](../08-smart-turn/)
<!-- END auto:navigation -->

Tasks 1 to 4 need no microphone and no keys.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Find the tool that the filler hurts most

**Task.** In the chapter, the filler delayed the answer of the 500 ms tool by 87 ms. For which tool
time is that delay largest, and how large is it? Work it out on paper from these numbers:

```text
model call 1                540 ms
the filler waits            300 ms after the tool starts
the voice starts            250 ms after it gets some text
"Let me check." lasts       867 ms
model call 2                580 ms
```

Then find the tool time from which the filler costs nothing at all. Check both answers by putting
your own values into `TOOL_TIMES_MS` in `tool_timeline_probe.py`.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

The filler starts to play at 540 + 300 + 250 = 1,090 ms, and it ends at 1,957.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

Without a filler, the answer starts at 540 + tool + 580 + 250. Compare that with 1,957.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

A tool of 587 ms or more is not delayed. The worst case is a tool that finishes just after the
timer goes off, at a little over 300 ms. Its answer could have started at 1,670 and starts at 1,957,
about 290 ms late.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

This is why the timer exists. If it went off at 0 ms, even the 50 ms timer request would pay for a
filler. If it went off at 1,500 ms, you would be back to a long silence. The probe sets the time in
`simulate`, so you can try both there.

</details>
<!-- END auto:exercise-hints -->

## 2. Say "Still looking."

**Task.** With the 4 second tool, the user hears "Let me check." and then nothing for 3.4 seconds.
Change `run_tools` so that a second line, "Still looking.", follows if the tool is still running
three seconds after the first one. It must not be said when the tool finishes earlier.

Before you run the probe, predict for a 4,000 ms tool: when does the second line start, and how long
is the longest silence now?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

You need no second timer task. `asyncio.wait` returns when the time is up and leaves the tools
running, so you can call it again on the same list.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

Loop over pairs of a line and a waiting time: `(FILLER, FILLER_AFTER_S)`, then `("Still looking.", 3.0)`.
Wait, check `unfinished`, and queue the line.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The second line starts at 540 + 300 + 3,000 + 250 = 4,090 ms, and the longest silence drops from
3,413 ms to 2,133.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

Now set the tool time to 3,400 ms. The tool finishes just after "Still looking." has been queued,
and the answer waits for it. A shorter wait between the lines would make this happen more often.

</details>
<!-- END auto:exercise-hints -->

## 3. The service that never answers

**Task.** The weather service accepts the request and then hangs. Write down what the user hears,
with times, from the final transcript until the bot apologises. `TOOL_TIMEOUT_S` is 8 seconds.

Check it by putting `10_000` into `TOOL_TIMES_MS`. The fake model always answers "It is sunny", so
read that as the apology. Then choose a better timeout for a weather lookup, and one for a payment.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Nothing waits for 10 seconds here, because `call_tool` gives up after 8.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

The filler plays from 1,090 to 1,957 ms. Then there is silence until 540 + 8,000 + 580 + 250 =
9,370 ms.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

For weather, 3 seconds is plenty, because an apology after 4 seconds is better than the right
answer after 9. A payment is different. If you stop waiting, you don't know whether it went through,
so a timeout should lead to a check and not to "please try again".

</details>
<!-- END auto:exercise-hints -->

## 4. Tool or session action?

**Task.** For each request, decide between a tool, which runs at once and returns a result, and a
session action, which runs after the reply. Say what the user would notice if you chose the other
one. Then compare with the list from `action_catalog.py`.

1. "Where is my order?"
2. "Book me a table for four at eight."
3. "Can I talk to a human?"
4. "Text me the address."

```bash
uv run python docs/teaching/07-tools/action_catalog.py
```

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Ask whether the next sentence of the bot depends on the outcome.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The order and the table are tools. The bot has to say where the order is, and whether there was a
table at eight.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

The transfer is an action. As a tool, it would hand the call over in the middle of "One moment,
I'll connect you."

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

The text message can be either. As an action, the bot can say "I'll text it to you", but it never
learns whether that worked. If it should say "I've sent it", make it a tool.

</details>
<!-- END auto:exercise-hints -->

## 5. Give the bot something ugly to read

**Task.** In `main.py`, let `get_weather` return what a real service might send back:

```python
return '{"station":"JP-44-0131","temp_c":17.2,"cond":"PTCLDY","obs":"2026-05-04T06:10Z"}'
```

Predict what the bot will say, then ask about Tokyo five times. Does it ever mention the station, or
the time in a form nobody would say? Now fix it in the tool, without changing the prompt.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The model usually cleans this up. You are looking for the one time in five or ten when it doesn't.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Listen for "17.2". Would a person say the ".2"?

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Return only what the user needs, in the words you would use: `Tokyo: partly cloudy, 17 degrees
Celsius.` This also makes the second model call shorter to read.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. Why does a question that needs a tool take two calls to the model?
2. Your tool takes 1.5 seconds and the user waits 2.9 after the transcript. Where do the other 1.4
   seconds go?
3. Why does the filler wait 300 ms before it is said?
4. The turn gap fell from 2.9 to 1.1 seconds. Did the user get the answer sooner, and which number
   would tell you?
5. What should the model receive when a tool crashes, and why not the error message itself?
6. A caller interrupts while a booking tool is running in EasyCat. What do you know about the
   booking?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 7 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 8 — Smart-turn →](../08-smart-turn/)
<!-- END auto:exercise-completion -->
