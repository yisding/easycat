# Chapter 14 — Exercises

<!-- BEGIN auto:navigation -->
[← Back to chapter](./README.md) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Chapter 15 — Operate in production →](../15-operate-in-production/)
<!-- END auto:navigation -->

None of the exercises needs an API key, a microphone or a speaker.

<!-- BEGIN auto:exercise-protocol -->
> **How to use these.** Write down what you expect before you run anything, then
> compare it with what happened. A wrong prediction is the useful kind: work out why
> before you move on. Hints are ordered from nudge to answer, so open one at a time.
<!-- END auto:exercise-protocol -->

## 1. Interrupt at another moment

In `barge_in_probe.py` the caller interrupts 500 ms after the voice begins. The voice needs 200 ms
for a word, and the fake TTS makes speech twice as fast as it plays.

Predict `words_written`, `caller_heard` and `agent_remembers` for the third agent
(`on_user_turn + apply_interruption`) if the caller interrupts after 1,500 ms. Then predict them for
250 ms. Change `INTERRUPT_AFTER_S`, run the probe both times, and explain each result that differs
from your prediction.

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

For `words_written`, count from the moment the agent starts, about 150 ms before the voice.

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

After 1,500 ms the voice is in its eighth word. EasyCat measures how much audio was played and cuts the
   text in proportion. It does not know where the words are in the sound.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

After 250 ms the caller has heard "Monday" and a bit. The fake TTS needs 300 ms to make the first
   sentence, so its length is not known yet. When there is no finished sentence to go by, EasyCat assumes
   15 characters per second.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

At 1,500 ms all 21 words are written, and the history ends in the middle of "Wednesday". At 250 ms it says
   "Mon", because a quarter of a second at 15 characters per second is not quite four letters. This voice
   speaks almost twice as fast as that. After the first finished sentence EasyCat knows its real speed.

</details>
<!-- END auto:exercise-hints -->

## 2. Custom action with a custom executor

Not every action is a hang-up. Suppose a chime should sound when the call ends. In the keyword
branch of `MyWorkflow`, queue a `CustomAction(name="play_chime", payload={"freq": 440})` just before
the hang-up. Write an executor that prints the frequency instead of playing it, and give it to the
session in `goodbye_probe.py`.

Before you run the probe: which lines of the output are new, and will the caller hear the chime
before or after the word "Goodbye"? What happens if you queue the action and forget the executor?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

This is a complete executor, with the two settings it needs. `goodbye_probe.py` passes `session_actions`
   already, so there you only add `action_executors=[ChimeExecutor()]` to `scripted_session(...)`.

   ```python
   from typing import Any

   from easycat import SessionActions, VoiceApp
   from easycat.session.actions import CustomAction, SessionAction, SessionActionResult
   from easycat.testing import ScriptedAgent


   class ChimeExecutor:
       def supports(self, action: SessionAction) -> bool:
           return isinstance(action, CustomAction) and action.name == "play_chime"

       async def execute(self, _session: Any, action: SessionAction) -> SessionActionResult:
           assert isinstance(action, CustomAction)
           frequency = action.payload["freq"]
           print(f"BEEP at {frequency} Hz")
           return SessionActionResult(metadata={"frequency": frequency})


   actions = SessionActions()
   actions.enqueue(CustomAction(name="play_chime", payload={"freq": 440}))
   app = VoiceApp(
       ScriptedAgent("Goodbye."),
       session_actions=actions,
       action_executors=[ChimeExecutor()],
   )
   ```

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

The journal records `session_action_requested`, `session_action_started` and `session_action_completed`
   for the chime, and then the same three for the hang-up. Without the executor nobody supports the action, so
   `session_action_failed` follows `session_action_requested`, and the hang-up still happens.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

EasyCat asks the executors in order and takes the first one whose `supports()` says yes. Yours come before the
   built-in one, so check the name as well as the type.

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

The chime comes about 40 ms after the transcript, when the bot has hardly said "Sure". The hang-up comes two
   seconds later. Your own actions run when the speech has been made, and only a hang-up, a transfer or a
   key press waits until the caller has heard it.

</details>
<!-- END auto:exercise-hints -->

## 3. Keep a web address out of the bot's mouth

`spoken_text_probe.py` shows that `https://example.com/hours` reaches the TTS. Write an output
processor that removes web addresses, and add it to `build_output_processors()` in `main.py`. Decide
first whether it has to come before or after `MarkdownStripProcessor`, and say why. Run the probe
again.

Then add the sentence "It costs $1,200." to `SENTENCES`. Would you write a processor for that too,
or leave it to the TTS?

<!-- BEGIN auto:exercise-hints -->
**Hints**

Try it first, then open one hint at a time.

<details markdown="1">
<summary>Hint 1 of 4</summary>

A processor is any object with this method:

   ```python
   class DropLinks:
       def process(self, payload, *, is_final, is_streaming):
           return TTSInput(re.sub(r"\s*https?://\S+", "", payload.text))
   ```

</details>

<details markdown="1">
<summary>Hint 2 of 4</summary>

In the Markdown original the address is glued to a bracket: `(https://example.com/hours)`. The pattern above
   takes the closing bracket with it and leaves the opening one behind.

</details>

<details markdown="1">
<summary>Hint 3 of 4</summary>

Put it after `MarkdownStripProcessor`, which has already turned the link into plain text. The result is "See
   our site for opening underscore hours."

</details>

<details markdown="1">
<summary>Hint 4 of 4</summary>

Most TTS services read amounts of money well, so try the voice before you write code. If you do write it,
   compare on sound and not on the text.

</details>
<!-- END auto:exercise-hints -->

## Self-check

<!-- BEGIN auto:self-check-protocol -->
> Close the chapter and answer from memory, out loud or in writing. If one question
> stops you, reread only the section that covers it, then try again.
<!-- END auto:self-check-protocol -->

1. An agent works in a chat window. Which three things does it need before it can talk on the phone?
2. Two agents write the same reply at the same speed. One returns it, the other yields it. What does
   the caller notice?
3. The caller interrupts, and your agent has no `apply_interruption`. What goes wrong, and when does
   it show?
4. What does deep mode give you, and what works without it?
5. Why does the agent put a hang-up into a queue instead of stopping the session?
6. Your agent raises an exception before the first word. What does the caller hear by default, and
   how do you change it?

<!-- BEGIN auto:exercise-completion -->
---

Replay every no-hardware checkpoint up to this chapter:

```bash
uv run python docs/teaching/offline_spine.py --run --through 14 --jobs 4 --show-evidence
```

- [Review the chapter narrative](./README.md)
- [Update the progress worksheet](../PROGRESS.md)
- [Complete the Generalise phase review](../PROGRESS.md#generalise-phase-review)
- [Continue to Chapter 15 — Operate in production →](../15-operate-in-production/)
<!-- END auto:exercise-completion -->
