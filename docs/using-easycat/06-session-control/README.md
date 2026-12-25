# Chapter 6: Control a Session

`VoiceApp.run("local")` starts a bot and returns when you press Ctrl+C. That is enough until you
want to show the transcript in your own window, start over when somebody taps "new conversation",
have the bot speak first, or let it finish saying goodbye before the line drops. For all of those
you need the object that is running the conversation. That object is a `Session`, and this chapter
is about what you can do with one between start and stop.

## Prerequisites

- Complete [chapter 5](../05-agent-bridges/), or know which agent object you will pass to EasyCat.
- Run `uv sync --extra quickstart --group dev` from the repository root.
- The `text` and `turn` modes need nothing else: no key, microphone or speaker.
- The live `voice` mode needs `OPENAI_API_KEY`, a microphone and headphones. Run
  `uv run easycat doctor` after exporting the key. If the key lives in `.env`, run
  `uv run easycat doctor --env-file .env`, and add `--env-file .env` after `uv run` in the voice
  command. For output that a script can read, use `uv run easycat doctor --json` or
  `uv run easycat doctor --env-file .env --json`.

## From config to session

```text
EasyConfig --create_session--> Session --start--> running --stop--> stopped
                               attach your        turns and         read the record,
                               callbacks here     events            nothing else
```

`EasyConfig` describes what you want. `create_session(config)` builds it and hands you a `Session`
that has not started, which is the moment to attach callbacks, before the first word can be missed.
A session runs once: after `stop()` you make a new one.

A `Session` is one conversation with one person. Your laptop needs one. A web or phone server needs
one per caller, and its server helper creates them for you ([chapter 9](../09-multi-caller/)).

## Watch one voice turn go by

```bash
uv run python docs/using-easycat/06-session-control/main.py turn
```

The session here is real and everything at its edges is scripted: a caller who speaks for 0.8
seconds, an agent that takes 150 ms to find its first word, and a voice that makes one second of
audio almost instantly. The script prints each event as it arrives:

```text
    90 ms  VADStartSpeaking
    90 ms  TurnStarted
   889 ms  VADStopSpeaking
  1390 ms  TurnEnded
  1390 ms  STTFinal            when are you open
  1390 ms  AgentRequestStarted
  1541 ms  AgentDelta          We are open
  1614 ms  AgentDelta          from nine to five.
  1615 ms  BotStartedSpeaking
  1615 ms  AgentFinal          We are open from nine to five.
  1635 ms  AudioOut            frame 1 of 50
  2646 ms  AudioOut            frame 50 of 50
  2666 ms  BotStoppedSpeaking  frame 50 of 50
```

VAD (voice activity detection) is the part that hears speech start and stop. An `AgentDelta` is a
piece of the reply as the model writes it. Three things in this list surprise people:

- **`TurnEnded` is about the caller.** It means they have finished speaking, and it comes before the
  agent starts. The half second in front of it is EasyCat waiting to be sure.
- **`STTFinal` does not mean they have finished.** It is a settled piece of transcript. Many
  services send several in one turn, and send them before `TurnEnded`. Wait for `TurnEnded` before
  you treat a question as complete.
- **`AgentFinal` does not mean the bot is quiet.** The text is complete, and here the caller has not
  heard any of it yet. `BotStoppedSpeaking`, a second later, is the event for "the voice has ended".

The caller can interrupt until `BotStoppedSpeaking`. If they do, you get `Interruption` in its place.
A "speaking" light that you switch on at `BotStartedSpeaking` therefore has to go out at either one.
[Scratch chapter 9](../../teaching/09-interruption/) builds interruption step by step.

## Listen to events

`session.on(EventType, handler)` calls your handler with every event of that type. The event carries
its values, a turn id and a timestamp:

```python
from easycat.events import AgentFinal, Error, Interruption, STTFinal

session.on(STTFinal, lambda event: show("you", event.text))
session.on(AgentFinal, lambda event: show("bot", event.text))
session.on(Interruption, lambda event: show("bot", "(interrupted)"))
session.on(Error, lambda event: log.error("%s failed: %s", event.stage.value, event.exception))
```

Give it a tuple of types to use one handler for several, or `Event` to hear everything. `on` returns
a subscription, and `subscription.unsubscribe()` ends it. The
[event catalog](../../reference/events.md) lists every type.

Connect `Error` early. When the agent raises an exception the caller hears nothing at all, unless you
set `on_agent_failure=` ([chapter 4](../04-tools-actions/)).

**Keep handlers short.** They run on the same event loop that moves the audio, so a handler that
spends 200 ms in a database call holds up the caller's sound by 200 ms. EasyCat logs a warning when
one takes longer than 5 ms, and logs and ignores any exception it raises. Library logging is off
with `debug="off"`, so neither message reaches you then. For slow work, put the event on an
`asyncio.Queue` and let a task of your own read it.

## Text turns use the real agent path

```bash
uv run python docs/using-easycat/06-session-control/main.py text
```

`create_text_session(agent=...)` builds a session with no audio parts. You supply the user's words
with `await session.send_text("...")` and get the reply back. Your agent runs through the same
adapter, timeouts, tool events and recording as in a call, which makes this good for a chat window
and for tests ([chapter 8](../08-testing-evals/)). The script sends two messages, resets, and sends a
third:

```text
Reply 1: Workflow turn 1: first message
Reply 2: Workflow turn 2: second message
Reply after reset: Workflow turn 1: after reset
Post-stop guard: Session has been stopped
```

`send_text` works only on a text session. In a voice session the user's words come from the audio.

## Have the bot speak without being asked

Greetings, reminders and "are you still there?" have no user turn in front of them. Use
`prompt_agent` once the session is running:

```python
await session.prompt_agent("The caller just joined. Greet them in one sentence.")
```

The text is an instruction to your agent, and its reply is spoken. A workflow with a plain
`on_user_turn(text)` method, or an agent with only `run(text)`, cannot see instructions. Pass
`role="user"` there, and it receives your text as if the user had said it. Without it, a `run(text)` agent
says nothing: `prompt_agent` returns an empty string, and the reason is in an `Error` event and in the log.

The call returns when the caller has heard the reply. If they talk over it, the await raises
`asyncio.CancelledError`, so catch that if the surrounding task has more to do.

`prompt_agent` takes the floor. A reply in progress is cut off, and so is a question the caller is
halfway through, so check `session.turn_state` first if the prompt can wait.

## Reset a conversation without replacing the session

| What you want | Call | What the user notices |
|---|---|---|
| Drop this reply, keep the conversation | `await session.cancel_turn()` | the bot goes quiet and remembers what you heard of the reply |
| Begin a new conversation | `await session.reset_state()` | the bot goes quiet and has forgotten everything |
| Finish this reply, then end | `await session.stop()` | the bot completes its answer and the session ends |
| End now | `await session.stop(force=True)` | the bot is cut off |

After the first two the session is still running and listening. In the `text` run above, "Workflow
turn 1" after the reset comes from the agent's counter going back to zero. EasyCat calls `reset()`
on your workflow if it has one. Neither call sends `Interruption` or `BotStoppedSpeaking`, so put out
your "speaking" light yourself.

## Use one public teardown verb

Every way of ending goes through `session.stop()`. It closes the providers, the transport and the
recording. Calling it twice is harmless.

The second half of the `turn` run ends the same call three ways, 200 ms into a one-second reply:

```text
End the call 200 ms into a one-second reply
stop()            played 50 of 50 frames
stop(force=True)  played  9 of 50 frames
end_call()        played 50 of 50 frames
```

- **`stop()` lets the bot finish.** The agent completes its answer and the caller hears it. They cannot
  interrupt it, because nothing would answer them. The wait ends after 10 seconds. If the caller is still
  talking or has hung up, there is no reply to wait for, and the session ends at once.
- **`stop(force=True)` cuts the bot off.** Use it when a provider is stuck, a deadline has passed, or
  silence matters more than the sentence.
- **`end_call()` is for the agent.** Its tool or workflow calls `actions.end_call(reason="...")`, as in
  [chapter 4](../04-tools-actions/), and EasyCat ends the call after that reply has been heard. There is
  no time limit, and by default the caller cannot interrupt this goodbye. EasyCat reads the request at the
  end of a turn, so calling it from a button in your app does nothing until the next turn ends.

If your code decides that the call is over and the caller should hear a goodbye, run
`await session.prompt_agent("Say goodbye.")` and then `await session.stop()`. The first line returns when
the goodbye has been heard.

On a phone or in a browser, sound that EasyCat has sent waits in a buffer at the other end before it is
played. EasyCat includes that wait when it decides that a reply has been heard.
[Chapter 10](../10-telephony/) shows why this matters.

### Who calls stop?

In a script, `run_session(session)` starts the session, waits until the conversation is over or you
press Ctrl+C, and then ends it at once. In your own async code, one line does it all:

```python
session = create_session(config)
await session.run()
```

`run()` starts the session and returns when the conversation is over: the caller left, the agent called
`end_call()`, or another part of your program called `stop()`. Then it stops the session, and does so
gently. If you cancel the task that runs it, the last sentence is still finished.

When you want to do something yourself during the call, use the context manager:

```python
async with session:
    await session.prompt_agent("Greet the caller.")
    await session.wait_ended()
```

Entering starts a voice session. Leaving calls `stop(force=True)`, so an exception cannot leave a
microphone or a provider connection open. If you leave the block while the bot is talking, it is cut
off: call `await session.stop()` inside the block first when the last reply matters. `wait_ended()`
returns when the conversation is over, as `run()` does.

Try it live, with headphones on:

```bash
uv run python docs/using-easycat/06-session-control/main.py voice
```

If the key is in `.env`:

```bash
uv run --env-file .env python docs/using-easycat/06-session-control/main.py voice
```

## Stopped does not mean uninspectable

A stopped session cannot take another turn, and it still has its record. As long as `debug` was not
`"off"`, `session.journal.read()` returns what happened and `session.export_debug_bundle(...)` saves
it to a file. Chapter 7 uses both to find out why a call went wrong.

## What you should be able to answer now

> When should I use `create_session` instead of `VoiceApp.run`?

When your code needs the session itself: to attach callbacks, speak first, reset, or decide when to
end.

> Why did my "bot is speaking" light go out too early?

It probably follows `AgentFinal`, which reports that the text is complete. Use `BotStoppedSpeaking`,
and `Interruption` for the replies that were cut short.

> Our agent says goodbye and the caller hears half of it. What should I check?

Whether something calls `stop(force=True)` or leaves an `async with session:` block at the same moment.
Let the agent use `end_call()`, or call plain `stop()`.

## What's next

Do [the exercises](./EXERCISES.md), then use the record a session leaves behind in
[chapter 7](../07-observability/).
