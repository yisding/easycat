# Chapter 6 Exercises

All but the last need no key and no audio hardware. Write your prediction down before you run
anything, change one thing at a time, and put the script back afterwards.

## 1. How long does each ending wait?

In `main.py`, change `REPLY_FRAMES` from 50 to 600, so the scripted reply lasts twelve seconds.
Predict how many of the 600 frames each of the three endings plays. Then run this, which now takes
about 45 seconds:

```bash
uv run python docs/using-easycat/06-session-control/main.py turn
```

<details markdown="1">
<summary>What you should see</summary>

`stop(force=True)` still plays 9 frames. `stop()` plays about 490, because it waits ten seconds and
then gives up. `end_call()` plays all 600. Its goodbye has no time limit, so a rambling one keeps the
line, and your bill, running.

</details>

## 2. What does the caller hear when the agent fails?

In `SupportDesk.on_user_turn`, replace the first line with:

```python
raise RuntimeError("model unavailable")
```

Predict the last event you will see, then run `turn` again. Now add this line in
`build_scripted_call`, next to `config.session_actions`:

```python
config.on_agent_failure = "Sorry, I hit a problem. Say that again?"
```

Run it once more. Which event tells your code that something went wrong in the first run? (The script does
not print it. Import `Error` from `easycat` and add it to `TIMELINE`.) And which one shows that the caller
heard something in the second?

<details markdown="1">
<summary>What you should see</summary>

Without the line, `AgentRequestStarted` is the last sign of life on the caller's side, and the event for your
code is `Error`. With the line, `BotStartedSpeaking`, `AudioOut` and `BotStoppedSpeaking` follow: the caller
heard your sentence.

</details>

## 3. Slow down a handler

In `print_one_turn`, put `time.sleep(0.2)` on the line above `elapsed_ms = ...`. In
`build_scripted_call`, change `debug="off"` to `debug="light"` so that EasyCat may log.

Predict what happens to the time of the first `AudioOut`. Run `turn`, compare it with the original
run, and read the warnings. Then explain why a handler that prints to a terminal is fine and one
that writes to a remote database is not.

## 4. Reset or stop?

In `run_text_demo`, move `await session.reset_state()` up so that it comes straight after the first
message. Predict the three "Workflow turn" numbers and check them:

```bash
uv run python docs/using-easycat/06-session-control/main.py text
```

Now replace the reset with `await session.stop()`. Why does the second message fail when after a
reset it worked?

## 5. Choose the ending

For each situation, name the call and say what the caller hears:

1. The agent has answered and the caller said "that's all, thanks".
2. The user taps "new conversation" while the bot is talking.
3. An operator clicks "disconnect" on an abusive caller.
4. A reply has gone wrong and you want silence, with the conversation kept.
5. You are closing the shop's web page at five o'clock, and the bot is in the middle of an answer.
6. The process has to exit now, and a provider has stopped responding.

<details markdown="1">
<summary>One set of answers</summary>

1. `end_call()` from the agent: a normal goodbye. 2. `reset_state()`: the bot goes quiet and starts
fresh. 3. `stop(force=True)`: cut off at once. 4. `cancel_turn()`: the bot goes quiet and remembers. 5.
`stop()`: the answer ends first. 6. `stop(force=True)`: cut off, without waiting for anything.

</details>

## 6. Try it live

```bash
uv run python docs/using-easycat/06-session-control/main.py voice
```

Say a long sentence, which the bot repeats back to you, and talk over it. Watch for "(you interrupted
the bot)". Then try again and say one quick word just as the bot reaches its last word. Did the
message appear the second time? EasyCat needs about a quarter of a second of speech before it calls
something an interruption. Use that and the `BotStoppedSpeaking` line from the `turn` run to explain
what you saw.

## Done when

You can say:

- which event means "the caller finished", which "the text is complete" and which "the voice has
  ended";
- why a slow callback is audible;
- how `stop()`, `stop(force=True)` and `end_call()` treat a reply in progress;
- which call fits when you want silence, a fresh start, or an end.
