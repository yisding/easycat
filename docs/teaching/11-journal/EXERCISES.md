# Chapter 11 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 12 — Evals + the Latency Budget →](../12-evals-and-latency/)
<!-- END auto:navigation -->

The three investigations in [the chapter](./README.md) are the main practice. Do those first. These
four build on them, and none needs a microphone or a key.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Made, and heard

**Task.** Save the turn from the start of the chapter. List its pieces of sound, and then the two
records that say when the bot spoke:

```bash
uv run python docs/teaching/11-journal/real_turn.py --save .easycat/real_turn.bundle
uv run python docs/teaching/11-journal/investigate.py .easycat/real_turn.bundle --name tts_audio
uv run python docs/teaching/11-journal/investigate.py .easycat/real_turn.bundle --name 'bot_*'
```

How long did the voice take to make its sound? How long does the user take to hear it, and which
record marks the end of that?

Suppose the user starts talking half a second after the last `tts_audio`. Which `turn_state_changed`
would you expect, one that says `barge_in` or one that says `vad_speech_start`? What about half a
second after `bot_stopped_speaking`?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

For the making, subtract the time of the first `tts_audio` from the last. For the hearing, multiply
the number of records by their `duration_ms`.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

60 pieces of 20 ms are 1,200 ms of sound, and they were made in about 350 ms. `bot_stopped_speaking`
comes a little more than 1,200 ms after the first piece.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

The state is `bot_speaking` until the reply has been heard, although the voice finished long before.
Speech in that stretch interrupts the bot: `barge_in`. After `bot_stopped_speaking` the state is
`idle`, and speech starts an ordinary turn: `vad_speech_start`.

</details>
<!-- END auto:exercise-hints -->

## 2. Two records per complaint

**Task.** Cover the table in the chapter. For each complaint write down the first two records you would
look for, and what each possible answer would tell you.

- "It answered a question I didn't ask."
- "It started talking while I was still reading out my card number."
- "It said it would look up my order, and then nothing happened."
- "Some mornings the first caller gets no answer at all."

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 5</summary>

For each one, first decide which side failed: hearing, deciding whose turn it is, thinking, or
   speaking. That already rules out most records.

</details>

<details markdown="1">
<summary>Hint 2 of 5</summary>

The wrong question: `stt_final`, then `agent_final`. If the transcript is right, the agent
   misunderstood it.

</details>

<details markdown="1">
<summary>Hint 3 of 5</summary>

The card number: the `stt_final` with half a number, then the reason on
   `user_paused -> processing`.

</details>

<details markdown="1">
<summary>Hint 4 of 5</summary>

The order: `tool_call_started`, then `tool_call_result`. A start without a result means the tool
   never came back or was cancelled. A result with nothing after it moves the question to the agent.

</details>

<details markdown="1">
<summary>Hint 5 of 5</summary>

The first caller: it happens once per process, so look at what belongs to the call and not to a
   turn. `provider_versions`, `warmup_completed` and `ws_reconnect_*` come before the caller speaks.
   Then compare `pending_commit_bytes` in the first turn with a later one.

</details>
<!-- END auto:exercise-hints -->

## 3. Plant a fault for someone else

**Task.** Make `real_turn.py` misbehave in a way that you can explain in one sentence. Change the
stand-ins, not EasyCat. Some ideas:

- `SlowAgent` stops for four seconds in the middle of its sentence.
- `SlowTTS` delivers its sound slower than it plays.
- `ScriptedVAD` reports a stop while the user is still speaking.

Save the recording with `--save .easycat/mystery.bundle` and give a colleague only that file and what a
caller would complain about. Can they name the cause? If you are alone, open it tomorrow.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

Write the complaint first, in the words of someone who does not know how the bot works.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

Run `uv run easycat inspect .easycat/mystery.bundle --issues` yourself. A fault that this finds at
   once is too easy.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

If your colleague cannot find it, ask which record was missing. In a real application you can add
   that record with `session.record("app.something", data={...})`.

</details>
<!-- END auto:exercise-hints -->

## 4. What did the turn filter hide?

**Task.** The second recording has a wait of about three and a half seconds between two pieces of
sound. Before you run this, predict which records it will list under `records_without_a_turn_id`:

```bash
uv run python docs/teaching/11-journal/session_context_probe.py
```

A colleague uses `--turn` for every investigation, "to cut the noise". Write them two sentences: when
that is the right first step, and what to do before saying "nothing happened in there".

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 3</summary>

The records with the turn's id show the agent finishing its text. The agent is not what was slow.

</details>

<details markdown="1">
<summary>Hint 2 of 3</summary>

A network connection is shared by all turns, so a record about it carries no turn id.

</details>

<details markdown="1">
<summary>Hint 3 of 3</summary>

Start with the turn to understand the order of events. When a gap has nothing in it, repeat the
   search with `--include-session-context`.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. In a normal turn the transcript is ready before `turn_ended`. What is EasyCat waiting for in
   between, and which field tells you which rule ended the wait?
2. A turn has `vad_start_speaking` and an empty `stt_final`. How would you tell a noisy cough from
   audio that never reached the recogniser?
3. The voice service stalls for one second in the middle of a reply. Why might the caller not notice?
4. The bot stops in the middle of a sentence. What do you look for in the next `stt_final` before you
   call it a barge-in?
5. Which kinds of facts have no turn id, and what goes wrong if you forget that?
6. `easycat inspect --issues` reports nothing. What can you conclude, and what can you not?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 11 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Continue to Chapter 12 — Evals + the Latency Budget →](../12-evals-and-latency/)
<!-- END auto:exercise-completion -->
