# Chapter 15 — Operate in production

<!-- BEGIN auto:navigation -->
**Progress: 16 of 16** · [← Chapter 14 — Bring your own agent](../14-bring-your-own-agent/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md)
<!-- END auto:navigation -->

> One call works. Now forty people call at once, one of your customers says the bot went quiet, and
> you want to install a new version without hanging up on anybody.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 13 — Swap Providers AND Transports (optional, one minute)</summary>

Answer from memory, then run the check:

A bot waits 500 ms to be sure the caller has finished. Its STT delivers the final text after
300 ms. If you buy an STT that needs only 30 ms, how much sooner does the bot answer?

```bash
uv run python docs/teaching/13-swap-providers-and-transports/critical_path_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## A phone call is not a web request

A web server answers a request in a tenth of a second and forgets it. If something goes wrong, the
browser asks again. Any server can answer, because nothing is remembered between two requests.

A call is different in every one of these points:

- **It lasts.** Five minutes is normal, and during all of it a new piece of sound arrives 50 times a
  second.
- **It has a memory.** The conversation, the half-finished sentence in the STT and the reply waiting
  to be played live in one process. You cannot move them to another server.
- **It cannot be repeated.** If the process dies, the caller hears the line go dead.
- **It cannot wait.** A page that takes two seconds is slow. A bot that says nothing for two seconds
  is broken.

The rest of this chapter follows from that list.

## Prerequisites

- [Chapter 11](../11-journal/) for reading journals and [chapter 12](../12-evals-and-latency/) for
  percentiles.
- `uv sync --extra quickstart --extra debugger --group dev`. The `debugger` extra is for the browser
  view of a recorded call.
- `OPENAI_API_KEY`. If it lives in `.env`, add `--env-file .env` after `uv run` in the commands
  below.
- Live runs may incur charges and send your audio and transcripts to OpenAI: review your billing and
  usage limits and the provider data-handling policies, and use non-sensitive test content.

Only `main.py` needs the key. The probes and the incident below run with `uv sync --group dev`
alone.

## Run it

```bash
uv run python docs/teaching/15-operate-in-production/main.py
```

Say a few sentences and press Ctrl-C. The script holds your one call the way a server holds many.
When the call is over it reads the journal, saves a bundle, and prints the commands that measure it
and open it in the browser.

## One session per call

A `Session` belongs to one caller. It has its own connection to the STT, its own history and its own
journal. You build a new one for each call and never use one twice, because the second caller would
inherit the first one's conversation.

What belongs to a session has to be closed with it: sockets, tasks, the journal file. The safest way
to write that is a block:

```python
async with session:
    await session.wait_ended()  # until the caller leaves, or the bot hangs up
```

Whatever happens inside, an exception included, leaving the block stops the session, and it does so
at once. If your code has nothing else to do during the call, `await session.run()` does the same as
the whole block, and it uses the gentler `session.stop()` at the end. The ways to end a call differ
in what the caller still hears:

| You write | A reply that is being spoken |
|---|---|
| `async with session:` or `await session.stop(force=True)` | is cut off |
| `await session.run()` or `await session.stop()` | is finished, for up to ten seconds; the caller cannot interrupt it any more |
| `end_call()` in the agent ([chapter 14](../14-bring-your-own-agent/)) | is finished, however long it is |

`stop()` has nothing to wait for if the bot has nothing to say, if the caller is speaking, or if the
caller has hung up. Then it ends the session right away.

A server has many calls open at once and needs a list of them. That is `SessionManager`:

```python
app = VoiceApp(agent)  # one description of the bot
manager = SessionManager()


async def handle_call(transport):
    session = app.session(transport)  # one session per caller
    await manager.run(session)
```

`manager.run()` is `session.run()`, and it keeps the session in the list under its `session_id`
while the call lasts. If the start fails, the session is stopped and its place in the list is free
again. If a *stop* fails, the place stays taken, so that you can see the session and try again. At
shutdown, `stop_all()` stops everyone and reports which ones failed. A server that has something of
its own to do during a call writes `async with manager.connection(key, session):` instead.

## Everyone shares one loop

Forty calls do not need forty threads. Python's event loop runs one small piece of work at a time: a
frame for caller A, a frame for caller B, a word from the model for caller C. Each piece takes a
fraction of a millisecond and then gives way at the next `await`. Most of a call is waiting, so this
works well.

It works as long as everybody gives way. Suppose caller B asks about an order, and your tool uses an
ordinary blocking database driver that takes 1.2 seconds:

```python
async def look_up_order(order_id):
    return database.query(order_id)  # no await: the loop stands still
```

The word `async` in front does not help. For 1.2 seconds Python does nothing else, and that includes
caller A, who has never heard of your database.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** Caller B's agent waits 1.2 seconds for a database. Under which of the three ways
> of writing that wait does caller A's call freeze too?
>
> ```bash
> uv run python docs/teaching/15-operate-in-production/neighbour_stall_probe.py
> ```
>
> **Look for:** only `blocking call` leaves caller A without service for more than 1,200 ms, and
> caller A's own journal shows the loop lag.
>
> **Then explain:** Explain why caller A suffers although nothing in caller A's code is slow.
<!-- END auto:offline-checkpoint -->

One run gave these numbers:

| Caller B's lookup | Longest time caller A was ignored | Loop lag in A's journal |
|---|---:|---:|
| `await` on an async client | 22 ms | 2 ms |
| a blocking call | 1,219 ms | 653 ms |
| the same call in a thread | 23 ms | 2 ms |

Caller A should be served every 20 ms, and in the second row nobody listened or spoke to A for over
a second. Every other caller in the process had the same second.

The repair is short. Use an async client if there is one. Otherwise hand the call to a thread and
wait for that:

```python
async def look_up_order(order_id):
    return await asyncio.to_thread(database.query, order_id)
```

This is for calls that *wait*. A long calculation in Python keeps the interpreter busy even from a
thread, so put that into another process.

The last column is how you find out. Once a second EasyCat sets an alarm for itself and notes how
late it went off, as `loop_lag_ms` in a `pipeline_heartbeat` record. Normal is a few milliseconds.
The number is smaller than the stall, because the loop froze in the middle of a second. A stall of
half a second can fall between two alarms and leave no trace, so a clean heartbeat is a good sign
and no proof.

## Turning callers away, and turning the server off

Each call costs some processor time, memory and an open connection to every provider. Above some
number, all calls get worse together. Where that is depends on your providers and your tools. The
[Docker guide](../../deployment/docker.md) starts with about ten sessions per vCPU and tells you to
measure.

What do you do with caller number eleven? A web server would let the request wait. A caller who
waits hears silence, and cannot tell a queue from a dead line. So **refuse at once**: a "busy"
answer lets the phone system try another server or play an announcement. Decide it before you build
a session, since building one already uses the resources you are short of. To serve more people you
start more processes, and each call stays in the process that answered it.

The other hard moment is a new version. Kill the process, and forty people are cut off in
mid-sentence. Instead you **drain** it:

1. Tell the load balancer "no new calls here, please". The process is still healthy, it is only not
   *ready*. That is why servers have two health checks, one for "am I alive" and one for "may I have
   more work".
2. Let the current calls end by themselves, up to a limit.
3. Stop what is left, with the `stop()` that lets a reply finish. Then close what the calls were
   using: database pools, shared clients. In the other order, the last callers lose their database
   while they are still talking.

Calls that last five minutes need a limit of more than five minutes, so rolling out a new version
takes longer than you are used to from web servers.

## Metrics say that, journals say why

You need two kinds of information, and one cannot replace the other.

**Metrics** are numbers about everybody: running calls, refused calls, errors per minute, the P95 of
the first sound, the loop lag. They are small, you keep them for months, and an alarm can watch
them. They cannot tell you what happened in one particular call at 14:02.

**Journals** are everything about one call: each transcript, each decision, each wait. They answer
exactly that question, and they are far too big and too private to put on a dashboard.

The connection between them is the session ID. Write it into your call log next to the phone
system's own ID, so that "the call at 14:02" leads you to one journal. Do not make it a label on a
metric: each call would become a new time series, and the metrics system would choke on them.

How much a journal keeps is up to `debug`, and you have to choose before the incident:

| `debug=` | Kept | After a crash |
|---|---|---|
| `"off"` | nothing | nothing |
| `"light"` | the latest 10,000 records, in memory | lost |
| `"full"` | everything, with audio, on disk | still there |

When a session stops normally, its journal stays readable in both cases, although the sockets and
providers are gone. That is how `main.py` can count events and save its bundle after the call. Exercise 4 looks at
the difference after a crash.

## One incident, from complaint to cause

A customer writes: "I asked your bot when you close, and it said nothing for ages." This script
produces that call. It runs two callers in one process and saves a bundle for each:

```bash
uv run python docs/teaching/15-operate-in-production/incident.py
```

**First, is it true?** Look at the waits in caller A's call.

```bash
uv run easycat latency docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle
```

```text
 turn         vad->stt  stt->req  req->token  token->tts  vad->tts
 turn-0001        62.6     140.0       251.2       117.9     571.6
 turn-0002        61.0     140.4      1550.0       102.6    1854.0
 turn-0003        61.2     139.8       250.8       102.3     554.2
```

It is true. The second answer took 1.9 seconds instead of 0.6, and all the extra time is in
`req->token`, the wait for the agent's first word. So the model was slow that time. Many
investigations end there.

**Was it the model?** If the whole process had stood still, the wait would look the same. The
heartbeat can tell the two apart. This command searches for a lag of 100 ms or more:

```bash
uv run easycat grep docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle \
  --regex --query 'loop_lag_ms\D+\d{3}' --json
```

```text
"turn_id": "turn-0002-972be49d",
"name": "pipeline_heartbeat",
"data": {"loop_lag_ms": 554.104, ...}
```

One match, in just that turn. The model is innocent. Even if its answer had arrived, nobody was free
to read it.

**Who stopped the loop?** Nothing in caller A's journal can say, because caller A did nothing wrong.
So look at who else was in the process at the time. The output above shows no clock, but every record
carries one, `timing.wall_ns` ([chapter 11](../11-journal/)). On a busy server you would compare it across
all the calls, with `load_bundle(path).records()` in Python. Here only one other call was running, so the
search is short:

```bash
uv run easycat grep docs/teaching/15-operate-in-production/runs/incident/caller-b.bundle \
  --query look_up_order
```

```text
 seq  turn       name                detail
  73  turn-0002  tool_phase_changed  tool_name=look_up_order; call_id=lookup-1; phase=start
  74  turn-0002  tool_phase_changed  tool_name=look_up_order; call_id=lookup-1; phase=result
```

Caller B asked about an order. The lookup is a blocking call, which you find by reading `ShopAgent`
in [`incident.py`](./incident.py).

**Did the fix work?** Replace the call with `await asyncio.to_thread(time.sleep, 1.4)`, record again
under another name, and compare:

```bash
uv run python docs/teaching/15-operate-in-production/incident.py --name fixed
uv run easycat diff docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle \
  docs/teaching/15-operate-in-production/runs/fixed/caller-a.bundle
```

Caller A's second turn is about 1,300 ms faster, and the other two are the same. Caller B still
waits for the lookup. That is B's own question, and what B should hear in the meantime is a matter
for [chapter 7](../07-tools/).

Notice what made this possible. Both calls had a journal, the journals of *other* calls were still
there, and you could tell which calls had been in the same process.

## Keep it from coming back

The next blocking call will be written by somebody who has not read this page. Let a machine look at
the number. `latency_gate.py` reads the output of `easycat latency PATH --json` and fails if a
percentile is over your limit:

```bash
uv run easycat latency docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle --json \
  | uv run python docs/teaching/15-operate-in-production/latency_gate.py \
      --metric 'vad->tts' --percentile p95 --max-ms 1000 --min-samples 3
```

```text
{"max_ms": 1000.0, "metric": "vad->tts", ..., "observed_ms": 1854.0, "reason": "over_budget", "status": "fail"}
```

Look at the P95 and not at the middle value: P50 here is 572 ms, and by that number nothing
happened. The gate also fails if there are too few turns to judge, because a missing measurement
should not look like a good one. Use at least twenty turns in earnest.

## Recordings of people

A bundle contains what somebody said to you, and with `debug="full"` also how it sounded. Names,
addresses and card numbers get spoken in calls. Decide these things before the first customer calls,
together with whoever is responsible for privacy where you work:

- **Do callers know?** Many places require you to tell them that they are recorded, or that they
  talk to a machine.
- **What do you store?** `DebugConfig(redaction="secrets")`, the default, removes API keys and keeps
  the transcripts. `"pii"` also removes transcripts, prompts, phone numbers and links, and they
  cannot be brought back. `DebugConfig(capture_audio=False)` never stores sound.
- **For how long?** By default old journals are packed into an archive folder.
  `DebugConfig(retention="delete")` removes them.
- **Who can open it?** The debugger has no login and belongs on `127.0.0.1`. For a colleague or a
  coding agent, make a redacted copy with `uv run easycat export PATH`.

## How EasyCat does it

You do not have to build the server parts of this chapter yourself. `VoiceApp` puts them around your
agent, for calls from a browser (`app.run("browser")`), over a WebSocket (`"websocket"`) or from a phone
(`"twilio"` or `"telnyx"`):

| You need | In EasyCat |
|---|---|
| one session per call | `app.session(transport)` for each caller, and a `SessionManager` inside |
| to refuse callers early | `max_sessions`. Set what you measured, for example 10 on one vCPU. Above it, a WebSocket is closed with code 1013 and a WebRTC offer gets a 503 |
| two health checks | `/health/live` and `/health/ready`; the second says `at_capacity` or `draining` |
| to drain | on `SIGTERM`, the server refuses new callers, lets each session finish the reply it is speaking, and stops what is left after `drain_timeout_s` |
| metrics | `/metrics` counts sessions, requests and refusals as JSON; latencies and the loop lag go out through OpenTelemetry |
| no open door | it does not listen beyond this machine without a token |

Mind what draining means here. The server does not wait for callers to finish: every call ends after the
reply that is being spoken, or at once if there is none. To let whole calls finish, take the server out of the
load balancer, wait until `/metrics` counts no `active_sessions`, and send the signal then.

The [multi-caller chapter](../../using-easycat/09-multi-caller/) shows the code, and
[production operations](../../using-easycat/11-production-ops/) and
[running production servers](../../deployment/production-servers.md) cover the deployment. For phone
calls, start with [`app.run("twilio")`](../../reference/telephony.md). If you build your own server,
[`examples/ws_supervisor_server.py`](../../../examples/ws_supervisor_server.py) shows a complete one.

## The `easycat` CLI

You have used several commands so far. These are the questions you will ask most often:

| Question | Command |
|---|---|
| Is this computer set up? | `uv run easycat doctor` |
| Which turn was slow, and where? | `uv run easycat latency PATH` |
| What happened in this call? | `uv run easycat show PATH` |
| Where is this word, tool or error? | `uv run easycat grep PATH --query TEXT` |
| Is the new version better? | `uv run easycat diff OLD NEW` |
| Can I listen to it? | `uv run easycat debug PATH` |
| What does this error code mean? | `uv run easycat explain CODE` |
| Something is wrong. Where do I start? | `uv run easycat explain troubleshooting` |

The [CLI page](../../cli.md) lists every command.

## Try breaking it

1. In `neighbour_stall_probe.py`, set `LOOKUP_S` to `0.3`. Caller A is still ignored for a third of
   a second. What does the loop lag say now?
2. In the same probe, give both calls the key `"caller-a"`. What does the manager do with the second
   one, and what would happen to the first caller if it replaced the session instead?
3. With a key and a microphone: run `main.py`, ask for a story and press Ctrl-C while the bot is
   telling it. Which row of the table under "One session per call" did you get? Look up
   `SessionManager.run` in `src/easycat/server/session_manager.py` to see why.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## The ladder, complete (really)

You started with a list of numbers from a microphone. Since then you have turned sound into text
while somebody was talking, decided when they had finished, spoken a sentence before the next one
was written, stopped when they interrupted, and removed the bot's own voice from its ears. You
measured all of it, exchanged every part, and kept one caller from silencing another.

When something goes wrong with a bot you have never seen, these questions will get you far:

- Which of the waits is it: the end of the turn, the STT, the agent, the voice, or the line?
- What did the caller hear, as opposed to what the agent wrote?
- What does the journal say happened, and which record would show that you are wrong?

From here, the [feature ladder](../../using-easycat/) builds applications with the parts you now
understand, [extending EasyCat](../../extending/) is for writing your own provider, transport or
bridge, and the [architecture page](../../architecture.md) maps the code.

## What changed in the code

Compared with chapter 14's `main.py`:

- The custom agent, the actions and the output processors are gone. This chapter is about what
  surrounds the agent.
- `app.session("local")` makes one session, and `manager.run(session)` serves it. `app.serve("local")`
  did both.
- Two event handlers print what is said, which `app.serve()` did as well.
- After the call, the script reads the stopped session's journal and counts the events. Then it
  writes the bundle itself, and prints the command that opens it in the browser debugger.

<!-- BEGIN auto:diff prev=14-bring-your-own-agent src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>14-bring-your-own-agent/main.py</code></summary>

```diff
--- docs/teaching/14-bring-your-own-agent/main.py
+++ docs/teaching/15-operate-in-production/main.py
@@ -1,15 +1,9 @@
-"""Chapter 14 — bring your own agent.
+"""Chapter 15 — operate in production.

-Chapter 13 handed EasyCat an agent built with the OpenAI Agents SDK. This script uses
-the same audio pipeline with a plain Python class as the agent. The class:
-
-1. streams its reply, so the first sentence can be spoken while the rest is written;
-2. stops writing when the caller interrupts, and corrects its own history afterwards;
-3. hangs up when the caller says goodbye, after the farewell has been spoken.
-
-Three output processors also adjust each piece of text just before the TTS reads it.
-
-    uv run python docs/teaching/14-bring-your-own-agent/main.py
+Run one live call the way a server runs many: one `VoiceApp` describes the bot, each call
+gets a session of its own, and a `SessionManager` holds the sessions while the calls last.
+Afterwards the journal can still be read, so the script counts what happened, saves a
+bundle, and prints the commands that open it.

 Dependencies:
     uv sync --extra quickstart --group dev
@@ -19,169 +13,76 @@
 from __future__ import annotations

 import asyncio
+import collections
 import contextlib
 import os
 import shlex
-from collections.abc import AsyncIterator
 from pathlib import Path
-from typing import TYPE_CHECKING

-from easycat import SessionActions, VoiceApp
-from easycat.agents.base import AgentRecorder
-from easycat.cancel import CancelToken
-from easycat.session.actions import EndCallAction
-from easycat.text import (
-    LLMOutputProcessor,
-    MarkdownStripProcessor,
-    default_pronunciation_processors,
-)
+from easycat import Session, SessionManager, VoiceApp
+from easycat.events import AgentFinal, STTFinal
+from easycat.journal import JournalRecordKind

-if TYPE_CHECKING:
-    from openai import AsyncOpenAI
-
-MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"


-def measurement_command(recordings: Path) -> str | None:
-    """The `easycat latency` command for the newest recording in a directory."""
-    newest = max(recordings.glob("*.zip"), key=lambda path: path.stat().st_mtime, default=None)
-    if newest is None:
-        return None
-    if newest.is_relative_to(Path.cwd()):
-        newest = newest.relative_to(Path.cwd())
-    return shlex.join(["uv", "run", "easycat", "latency", str(newest)])
+def _display_path(path: Path) -> Path:
+    return path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path


-def build_output_processors() -> list[LLMOutputProcessor]:
-    """Turn text written for a screen into text written for a voice."""
+def reading_commands(bundle: Path) -> list[str]:
+    """How to measure this recording, and how to open it in the browser debugger."""
+    easycat = ["uv", "run", "easycat"]
+    path = str(_display_path(bundle))
     return [
-        MarkdownStripProcessor(),
-        *default_pronunciation_processors(
-            name_pronunciations={"easycat": "ee zee cat"},
-            phone_ellipsis_count=1,
-        ),
+        shlex.join([*easycat, "latency", path]),
+        shlex.join([*easycat, "debugger", "serve", path]),
     ]


-class MyWorkflow:
-    """An agent with no framework: a message list and the OpenAI chat API."""
+def build_app() -> VoiceApp:
+    """Describe the bot. A server does this once, when it starts."""
+    from agents import Agent  # type: ignore[import-untyped]

-    def __init__(self, client: AsyncOpenAI, actions: SessionActions) -> None:
-        self._client = client
-        self._actions = actions
-        self._history: list[dict] = [
-            {
-                "role": "system",
-                "content": (
-                    "You are a helpful voice assistant. Your words are read aloud, so write "
-                    "plain sentences without lists or links. Keep replies under two sentences."
-                ),
-            }
-        ]
-
-    async def on_user_turn(
-        self,
-        text: str,
-        *,
-        recorder: AgentRecorder,  # naming this parameter selects deep mode
-        cancel_token: CancelToken | None,
-    ) -> AsyncIterator[str]:
-        self._history.append({"role": "user", "content": text})
-
-        # A keyword check keeps the example short. A real agent would use a tool call.
-        if any(w in text.lower() for w in ("bye", "hang up", "goodbye")):
-            # This only queues the request. EasyCat hangs up after the farewell has been
-            # spoken. no_interrupt=True: talking over the farewell does not cancel it.
-            self._actions.enqueue(
-                EndCallAction(reason="user requested hang-up", no_interrupt=True)
-            )
-            reply = "Sure, ending the call. Goodbye."
-            self._history.append({"role": "assistant", "content": reply})
-            yield reply
-            return
-
-        stream = await self._client.chat.completions.create(
-            model=MODEL,
-            reasoning_effort="none",
-            messages=self._history,
-            stream=True,
-        )
-        full = ""
-        try:
-            async with stream as response_stream:
-                async for chunk in response_stream:
-                    if cancel_token is not None and cancel_token.is_cancelled:
-                        break
-                    delta = chunk.choices[0].delta.content or ""
-                    if not delta:
-                        continue
-                    full += delta
-                    yield delta
-        finally:
-            # This also runs when EasyCat closes the generator after a barge-in. Store what
-            # was written; apply_interruption then cuts it back to what was heard.
-            if full:
-                self._history.append({"role": "assistant", "content": full})
-
-    def apply_interruption(self, delivered_text: str) -> None:
-        """EasyCat calls this after a barge-in with the text the caller heard."""
-        suffix = "..." if delivered_text else ""
-        self.replace_last_assistant_text(f"{delivered_text}{suffix}")
-
-    def replace_last_assistant_text(self, text: str) -> None:
-        """Change the last reply, unless the caller has spoken since."""
-        for message in reversed(self._history):
-            if message["role"] == "assistant":
-                message["content"] = text
-                return
-            if message["role"] == "user":
-                # Nothing was written for this turn. Leave the previous reply alone.
-                return
-
-    def snapshot_state(self) -> dict[str, object]:
-        """Choose what a debug bundle may contain about this agent: counts, no words."""
-        last_assistant = next(
-            (
-                str(message["content"])
-                for message in reversed(self._history)
-                if message["role"] == "assistant"
-            ),
-            "",
-        )
-        return {
-            "message_count": len(self._history),
-            "history_roles": [str(message["role"]) for message in self._history],
-            "last_assistant_chars": len(last_assistant),
-            "session_action_pending": self._actions.has_pending,
-        }
+    agent = Agent(
+        name="assistant",
+        instructions="You are a helpful voice assistant. Keep replies brief.",
+    )
+    # debug="full" would write the journal to disk, so that it survives a crash.
+    return VoiceApp(agent, debug="light")


-async def talk() -> None:
-    from openai import AsyncOpenAI
+async def take_call(app: VoiceApp, manager: SessionManager) -> Session:
+    """Serve one caller. A server does this for each of them, with a fresh session."""
+    session = app.session("local")
+    session.on(STTFinal, lambda event: print(f"You: {event.text}"))
+    session.on(AgentFinal, lambda event: print(f"Bot: {event.text}"))
+    print(f"Session {session.session_id} starts. Talk, and press Ctrl-C to stop.\n")
+    with contextlib.suppress(asyncio.CancelledError):  # Ctrl-C
+        await manager.run(session)
+    return session

-    # This script created the client, so this script closes it, after the session.
-    async with AsyncOpenAI() as client:
-        actions = SessionActions()  # the workflow adds requests, the session runs them
-        app = VoiceApp(
-            MyWorkflow(client, actions),  # EasyCat finds on_user_turn and wraps it in a bridge
-            session_actions=actions,
-            output_processors=build_output_processors(),
-            on_agent_failure="Sorry, I lost my train of thought. Could you say that again?",
-            record_to=RUNS_DIR,
-        )
-        print("Talk to your custom agent. Say 'goodbye' to have it hang up.\n")
-        # app.run() does the same with an event loop of its own. This one is running already.
-        await app.serve("local")
+
+def report(session: Session) -> None:
+    """Read the journal of a session that has stopped, and save it."""
+    counts = collections.Counter(
+        record.name for record in session.journal.read() if record.kind is JournalRecordKind.EVENT
+    )
+    print("\nThe call is over. Its most frequent events:")
+    for name, count in counts.most_common(5):
+        print(f"  {count:>4}  {name}")
+
+    bundle = RUNS_DIR / f"ch15-{session.session_id}.bundle"
+    RUNS_DIR.mkdir(exist_ok=True)
+    session.export_debug_bundle(bundle)
+    print(f"\nWrote {_display_path(bundle)}. Measure it, and look at it, with:")
+    print(*(f"  {command}" for command in reading_commands(bundle)), sep="\n")


 def main() -> None:
     if not os.getenv("OPENAI_API_KEY"):
         raise SystemExit("Set OPENAI_API_KEY.")
-    with contextlib.suppress(KeyboardInterrupt):
-        asyncio.run(talk())
-    if command := measurement_command(RUNS_DIR):
-        print(f"Measure the last call with:\n  {command}")
+    report(asyncio.run(take_call(build_app(), SessionManager())))


 if __name__ == "__main__":
```

</details>
<!-- END auto:diff -->
