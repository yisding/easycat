# Session

A `Session` is one live conversation. `app.run(...)` makes and stops them for you. Make one yourself to watch it,
to steer it from your own code, or to use it in a server of your own.

```python
from easycat import VoiceApp
from easycat.events import AgentFinal, STTFinal


async def main(agent) -> None:
    session = VoiceApp(agent).session("local")
    session.on(STTFinal, lambda event: print("You:", event.text))
    session.on(AgentFinal, lambda event: print("Bot:", event.text))
    await session.run()
```

`app.session(where)` takes `"local"`, `"text"` or a [transport](../extending/transport.md). The new session has not
started, so your handlers miss nothing. A handler may be async. It runs on the loop that moves the audio, so keep it
short. `session.on` returns a subscription with an `unsubscribe()` method. [Events](events.md) lists what you can
listen to.

In a server, let `app.run` keep the calls and make each session in `per_session`:

```python
def open_session(app, transport):
    session = app.session(transport)
    session.on(AgentFinal, lambda event: print(session.session_id, event.text))
    return session


app.run("browser", per_session=open_session)
```

## From start to stop

| Call | What it does |
|---|---|
| `await session.run()` | Starts, waits until the conversation is over, and stops gracefully. Also when its task is cancelled. |
| `async with session:` | Starts, runs your code, and stops with `force=True` at the end of the block. |
| `await session.wait_ended()` | Waits until the caller leaves, the bot ends the call, or something stops the session. |
| `await session.stop()` | Stops gracefully: the bot finishes the answer that it is giving, for up to 10 seconds. It does not wait for a caller who is still talking, and a greeting is cut off. |
| `await session.stop(force=True)` | Cancels the answer, and stops at once. |

A session runs once. Calling `stop()` again does no harm. Each stop releases everything: the connections, the
transport and the recording.

## During the conversation

| Call | What it does |
|---|---|
| `await session.send_text("Hello")` | One turn of a text session. Returns the answer. Voice sessions refuse it. |
| `await session.prompt_agent("Two minutes left.")` | Lets the agent say something that nobody asked for. The text is an instruction, or with `role="user"` something the caller could have said. An agent that is only a `run(text)` method takes nothing but `"user"`. With `speak=False` you get the answer back and nobody hears it. |
| `await session.cancel_turn()` | Cuts the current answer. The agent remembers only what was heard, as after an interruption. |
| `await session.end_call()` | Hangs up now. The tools of an agent use `SessionActions.end_call()` instead, which lets the bot finish. |
| `await session.start_turn()`, `await session.end_turn()` | The button of push-to-talk. |
| `await session.reset_state()` | Forgets the conversation. |
| `session.record("app.order", data={"id": 7})` | Adds a line of yours to the recording. The name starts with `app.`. |
| `session.set_audio_capture_enabled(False)` | Stops recording sound, for a caller who says no. Words and events are still recorded. `None` goes back to what `DebugConfig.capture_audio` says. |
| `await session.play_dtmf_tones("123#")` | Plays key tones on the live stream, after what the bot is saying. `w` and `W` are pauses. |

`play_dtmf_tones` returns when the tones have been sent. `await playback.wait(timeout)` on its result then says
`"played"`, `"timeout"`, `"disconnected"`, or `"estimated"` when the transport cannot know. An interruption does not
cut the tones, and a graceful stop waits for them. Do not await it in a handler of `AudioOut` or `Error`, which would
wait for itself. Use `asyncio.create_task` there.

## Afterwards

The recording stays readable after a stop, unless the app has `debug="off"`:

- `session.journal.read()` returns the records of the conversation.
- `session.export_debug_bundle("call.zip")` writes a file for `easycat show`, `replay` and the debugger. Set
  `record_to="runs"` on the app to get one of every conversation.

[Observability](../observability.md) says what is in them.

## Many sessions in a server of your own

`SessionManager` keeps the sessions that are running, so that you can stop them all when the server shuts down:

```python
import asyncio

from easycat import SessionManager

manager = SessionManager()


async def handle(transport) -> None:  # once per connection
    session = await asyncio.to_thread(app.session, transport)
    await manager.run(session)


async def shut_down() -> None:
    report = await manager.stop_all()
    for failure in report.failures:
        print(f"{failure.key} did not stop: {failure.exception}")
```

Making a session can load a model from disk. `asyncio.to_thread` keeps that away from the callers who are talking.
`stop_all` tries every session, and its `SessionStopReport` has `ok`, `attempted_keys`, `stopped_keys`, `failed_keys` and
`failures`. A session that failed to stop stays registered, so you can call `stop_all(force=True)`.

Before you write such a server, see whether `app.run("websocket")` or [the routes for an existing
server](../deployment/production-servers.md) do what you need.
