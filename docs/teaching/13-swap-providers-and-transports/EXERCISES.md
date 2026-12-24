# Chapter 13 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 14 — Bring your own agent →](../14-bring-your-own-agent/)
<!-- END auto:navigation -->

Exercises 1 and 2 need no API key, microphone or speaker.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Which upgrade would you buy?

Your bot has an STT that needs 900 ms for its final text and writes no punctuation, an agent that
needs 400 ms, and a TTS that needs 150 ms. You can afford one of these:

- **A:** an STT that needs 300 ms, still without punctuation
- **B:** an agent that needs 250 ms
- **C:** the same slow STT, but it now writes "What time is it?" with the question mark

Work out the time to first audio for today's bot, for A, B and C, and for A and C together. Then add
the five rows to `SWAPS` in `critical_path_probe.py` and run it. Which upgrade is worth nothing on
its own, and why is it worth something together with another one?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

For each row, first decide which of the two parallel waits is longer. Only then add the agent and the
   TTS.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

A row looks like this:
   `"today": replace(BASELINE, stt_final_ms=900),`
   and `transcript="What time is it?"` is how you give it punctuation.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

Today is 900 + 400 + 150 = 1,450. A saves 600 ms on the STT but only 400 ms for the caller, because the
   500 ms endpoint wait takes over: 1,050. B gives 1,300.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

C still gives 1,450: the wait drops from 500 to 200 ms, but everyone is waiting for the STT anyway. With
   A and C together the longer wait is the STT's 300 ms, which makes 850.

</details>
<!-- END auto:exercise-hints -->

## 2. A third provider mix

Add `--provider-mix cartesia` to `main.py`, with Cartesia for both STT and TTS. Before you run
anything, write down how many lines you expect to change, who will decide on your laptop that you
have finished speaking, and whether you will still be able to interrupt the bot.

Then add `"cartesia"` to `PROVIDER_MIXES` and a placeholder `CARTESIA_API_KEY` to `PLACEHOLDER_KEYS`
in `matrix_probe.py`, run it, and compare `cartesia-local` with `openai-local`. Then find two ways
to keep Cartesia's STT and let EasyCat decide when you have finished.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Cartesia is already registered on both sides, so `provider_mix()` only has to return
   `{"stt": "cartesia", "tts": "cartesia"}`. Add the name to the `--provider-mix` choices and refuse to
   start without `CARTESIA_API_KEY`, as the other mix does.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The three new rows say `"vad_used_for": "barge-in only"`, and Smart Turn is off even on Local. Plain
   `cartesia` selects a model that decides by itself when the caller has finished. You can still interrupt
   the bot.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

One way is `"cartesia/ink-whisper"`, a model that leaves the decision to EasyCat. The other is to keep
   plain `cartesia` and pass `smart_turn=True`. Both rows then say `"turns and barge-in"`.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

To hear the mix you need a key and `uv sync --extra quickstart --extra cartesia --group dev`. With plain
   `cartesia`, `uv run easycat latency PATH` shows next to nothing under `stt->req`: there is no endpoint
   wait left to sit out. The time Cartesia takes to decide is in `vad->stt`.

</details>
<!-- END auto:exercise-hints -->

## 3. Fast or steady

Needs keys and a microphone. Ask "What time is it in Lisbon?" about twenty times with each provider
mix, on the same transport, and read each bundle with `uv run easycat latency PATH --json`.

Which mix has the lower P50 for `vad->tts`? Which one has the smaller P95 divided by P50? If they
are not the same mix, which one would you put on a phone line? And what would you have to add before
you could say which *transport* is faster?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

P95 divided by P50 says how steady a bot is. 1.2 means a bad turn is hardly longer than a normal one; 4
   means that every now and then the caller wonders whether the line is dead.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

With five turns the P95 is nearly the worst single turn. That is why you need about twenty.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

Look at the column that varies most. If it is `req->token`, the difference between the mixes may be chance,
   because both use the same agent.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

`easycat latency` stops when the first speech reaches EasyCat. To compare transports, add the
   browser's own `getStats()` numbers, or a recording of the phone call.

</details>
<!-- END auto:exercise-hints -->

## Bonus. Press a key on a real call

Needs a Twilio development account and number. Do not try this on a line that customers use.

Some calls end up at a menu: "for opening hours, press 1". Give the agent a tool that presses a key
with `SendDTMFAction` from [chapter 7](../07-tools/). Predict what happens to your bot after the
tone, then look it up in the journal. Run the same agent on `--transport local` and compare.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

Create `actions = SessionActions()`, pass `session_actions=actions` to `EasyConfig`, and let the tool call
   `actions.send_dtmf("1")`, which queues a `SendDTMFAction`. [Chapter 14](../14-bring-your-own-agent/) shows the same
   queue at work.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

In the journal, look for `session_action_requested`, `session_action_started` and
   `session_action_completed`.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

By default EasyCat asks Twilio's REST API to play the tone. That replaces the instructions for the call,
   so the audio stream ends and the bot is gone. The completed record says so with
   `media_stream_replaced: true`. With `TwilioSessionActionConfig(..., dtmf_mode="in_band")` the tone is
   played as sound on the same stream, and the bot stays on the line.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

On your laptop there is no phone line to press a key on. The journal shows `session_action_failed` with
   `No session action executor for send_dtmf`, so you find out, instead of a silent no-op.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. Your STT needs 100 ms, your endpoint wait is 500 ms, and somebody offers you an STT that needs 20
   ms. What does the caller gain?
2. Why can an STT that writes punctuation make the bot faster without being faster itself?
3. You switch to an STT that decides on its own when the caller has finished. Which settings stop
   having an effect, and what does EasyCat still use its VAD for?
4. One 20 ms packet gets lost. What does the listener hear over a WebSocket, and what over WebRTC?
5. A bot that felt quick on your laptop is slower on the phone, with the same providers. Which
   default do you check first?
6. Why does EasyCat ask Deepgram for 8,000 Hz speech on a phone call, and what does it do about
   OpenAI, which only delivers 24,000 Hz?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 13 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 14 — Bring your own agent →](../14-bring-your-own-agent/)
<!-- END auto:exercise-completion -->
