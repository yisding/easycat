# Chapter 14 — Bring your own agent

<!-- BEGIN auto:navigation -->
**Progress: 15 of 16** · [← Chapter 13 — Swap Providers AND Transports](../13-swap-providers-and-transports/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 15 — Operate in production →](../15-operate-in-production/)
<!-- END auto:navigation -->

> Replace the agent framework with a plain Python class, and learn the three things a voice runtime
> asks of any agent: hand over words early, stop when told, and remember what the caller heard.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 12 — Evals + the Latency Budget (optional, one minute)</summary>

Answer from memory, then run the check:

You can take 200 ms off the agent, or 200 ms off the wait at the end of the turn. What does
each do to the dashboard's number, and what does it do for the caller?

```bash
uv run python docs/teaching/12-evals-and-latency/where_is_the_wait.py
```

</details>
<!-- END auto:spaced-retrieval -->

## The bot that thinks it said more than it did

A caller asks for the week's weather. The agent writes seven sentences, one for each day. The voice
gets as far as "Monday is", and the caller says: "Wait, start with the weekend."

In a chat window this cannot happen. The reply appears, the user reads it, and both have the same
text in front of them. On a call there are now two versions. The agent has a complete forecast in
its history. The caller has heard two words. If the next question is "and Tuesday?", the agent
answers "Rain, as I said", and the caller wonders when it said so.

So an agent that works well in a chat needs three more things before it can talk:

1. **Hand over the words as you write them.** The first sentence can be spoken while the fifth is
   being written.
2. **Stop when you are told.** The rest of the reply is no longer wanted.
3. **Remember what was heard.** The history has to say what reached the caller, which is less than
   what was written.

Agent frameworks each have their own way to do this. EasyCat hides the differences behind a small
adapter called a **bridge**. In this chapter you write the agent yourself, so you see what the
bridge needs.

## Prerequisites

- [Chapter 6](../06-streaming-agent/) for streaming and [chapter 9](../09-interruption/) for
  interruption.
- `uv sync --extra quickstart --group dev`
- `OPENAI_API_KEY`. Check it with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if it lives in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- Live runs may incur charges and send your audio and transcripts to OpenAI: review your billing and
  usage limits and the provider data-handling policies, and use non-sensitive test content.

The three probes in this chapter need no key and no microphone.

## Run it

```bash
uv run python docs/teaching/14-bring-your-own-agent/main.py
```

Ask for something long, such as "tell me about the history of coffee", and interrupt. Then ask "what
was the last thing you said?". Finally say "goodbye" and let the bot hang up.

The audio side is the one from chapter 13. The agent is `MyWorkflow`, a class with a list of
messages and a call to the OpenAI API, and no framework.

## Written and heard are two different texts

A model writes much faster than anyone speaks. Suppose it writes a word every 40 ms, and the voice
needs 200 ms to say one. Half a second after the voice begins:

```text
written   Monday is sunny. Tuesday brings rain. Wednesday is windy. Thursday is cold. Friday is warm.
heard     Monday is
```

EasyCat knows how much audio it sent and how long it has been playing, and from that it estimates
the second line ([chapter 9](../09-interruption/)). But the history belongs to your agent, and only
your agent can change it.

The next script interrupts four versions of the same agent at the same moment. The versions differ
only in what they offer to EasyCat.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** The caller interrupts half a second into a seven-sentence forecast. What does each
> agent believe it has told the caller?
>
> ```bash
> uv run python docs/teaching/14-bring-your-own-agent/barge_in_probe.py
> ```
>
> **Look for:** all four callers heard `Monday is`, but only the two agents with
> `apply_interruption` remember exactly that.
>
> **Then explain:** Describe what the caller would notice on the next question if the history
> were left as it is.
<!-- END auto:offline-checkpoint -->

One run gave this:

| Agent | First sound after | Words written | Caller heard | Agent remembers |
|---|---:|---:|---|---|
| `run()` | 893 ms | 21 | Monday is | all seven sentences |
| `on_user_turn` | 151 ms | 15 | Monday is | five sentences |
| `on_user_turn` + `apply_interruption` | 151 ms | 15 | Monday is | Monday is |
| deep mode + `apply_interruption` | 151 ms | 15 | Monday is | Monday is |

The rest of the chapter goes through that table from top to bottom.

## Four steps from a function to a voice agent

### 1. Return a string

The smallest agent EasyCat accepts has one method:

```python
class Agent:
    async def run(self, text: str) -> str:
        return await write_the_whole_reply(text)
```

It works, and every reply starts late. EasyCat gets nothing until the last word is written, so 21
words at 40 ms each are over 800 ms of silence, and a longer answer means a longer silence. `run()`
also gets only the newest sentence. If the agent needs the conversation so far, it has to keep it.

### 2. Hand over pieces

Rename the method to `on_user_turn` and `yield` instead of `return`:

```python
    async def on_user_turn(self, text: str):
        async for word in ask_the_model(text):
            yield word
```

EasyCat collects the pieces into sentences and sends each one to the TTS as soon as it is complete.
The first sentence was ready after three words, and the voice began at 151 ms.

This also gives you the second requirement. When the caller interrupts, EasyCat stops asking for
more and closes the generator. In the probe, the model had written 15 words instead of 21. If your
code is in the middle of an `await` at that moment, a cancellation is raised there, so clean up in a
`finally` block. The same goes for a tool that is halfway through a booking:
[chapter 7](../07-tools/) shows how to protect it.

### 3. Correct the history

So far the agent has no memory. Give it one, a list like the one from chapter 5:

```python
class Agent:
    def __init__(self):
        self.history = []

    async def on_user_turn(self, text: str):
        self.history.append({"role": "user", "content": text})
        written = ""
        try:
            async for word in ask_the_model(self.history):
                written += word
                yield word
        finally:
            self.history.append({"role": "assistant", "content": written})
```

The `finally` matters. When EasyCat closes the generator after an interruption, the lines after the loop
never run, and the reply would be missing from the history altogether.

Now the last entry holds everything that was *written*. EasyCat calls one more method after an
interruption, if the agent has it:

```python
    def apply_interruption(self, delivered_text: str) -> None:
        self.history[-1]["content"] = delivered_text
```

`delivered_text` is the estimate of what the caller heard. With this method the last column of the
table finally agrees with the one before it. `MyWorkflow` in [`main.py`](./main.py) also adds `...`
at the end, so that the model can see it was cut off, and it checks that it changes the reply of
*this* turn and not an older one.

Leave the method out and nothing fails. The bot keeps talking to people as though they had heard
everything. The journal has a record of it, `assistant_interruption_notified`, with
`notified: false`.

Expect the estimate to be off by a word or so. EasyCat knows how much of a sentence was played, and
assumes that every letter in it takes equally long to say. If the caller interrupts while the audio
of the sentence is still being made, even its length is a guess, based on how fast the voice spoke so
far. Exercise 1 shows both cases.

### 4. Look inside

A method that names a `recorder` parameter gets two more objects:

```python
    async def on_user_turn(self, text: str, *, recorder, cancel_token):
```

EasyCat calls this **deep mode**. The `recorder` writes your own steps into the journal, for example
the start and the result of a tool, so that chapter 11's tools can show them. The `cancel_token`
lets code that does a lot between two `yield`s ask whether the reply is still wanted. For a simple
loop like ours it changes nothing, as the last two rows of the table show. Streaming and a correct
history do not depend on it.

`MyWorkflow` also has a `snapshot_state()` method. It decides what a debug bundle may contain about
the agent. This one gives the number of messages and the length of the last reply, and no words.

## Say goodbye, then hang up

The caller says "goodbye". Your agent wants to answer and then end the call. If it stopped the
session right there, the answer would never be heard: at that moment it exists only as text.

So the agent does not hang up. It puts a request into a queue that it shares with the session, and
yields its reply:

```python
self._actions.enqueue(EndCallAction(reason="user requested hang-up", no_interrupt=True))
yield "Sure, ending the call. Goodbye."
```

EasyCat picks the request up when the reply is complete. This probe runs the class from `main.py` in
a real session, with a fake voice that makes one second of sound for each of the two sentences:

```bash
uv run python docs/teaching/14-bring-your-own-agent/goodbye_probe.py
```

```text
   0 ms  stt_final: goodbye
  29 ms  tts_payload_prepared: Sure, ending the call.
  29 ms  tts_payload_prepared: Goodbye.
  31 ms  bot_started_speaking
  31 ms  agent_final: Sure, ending the call. Goodbye.
2032 ms  session_action_requested
2032 ms  session_action_started
2032 ms  session_action_completed
2032 ms  bot_stopped_speaking
```

All the sound was made after about 30 ms, and playing it takes two seconds. A hang-up at 31 ms would
have thrown nearly all of it away, so EasyCat waits until the caller should have heard the last word
([chapter 9](../09-interruption/) explains how it can tell). Transferring the call and pressing keys
on the phone line wait in the same way.

An action of your own does not wait. It runs as soon as the speech has been *made*, so if it opens a
door, the door may open during the sentence that announces it. If that matters, open the door in a
handler for the `BotStoppedSpeaking` event instead.

`no_interrupt=True` means that the farewell cannot be interrupted. If the caller speaks during it,
the bot still finishes its sentence and hangs up. On a real phone line, EasyCat can end the call
through Twilio's API.

## Written for the eye, read to the ear

A model writes for a screen. A TTS may read out the asterisks around a bold word, rush through a
phone number, and guess at a product name. **Output processors** change each piece of text just
before the TTS gets it:

```python
[
    MarkdownStripProcessor(),
    *default_pronunciation_processors(  # names, then pauses inside phone numbers
        name_pronunciations={"easycat": "ee zee cat"},
        phone_ellipsis_count=1,
    ),
]
```

You can compare the two texts without any sound:

```bash
uv run python docs/teaching/14-bring-your-own-agent/spoken_text_probe.py
```

```text
model   Welcome to **EasyCat**.
TTS     Welcome to ee zee cat.

model   Call me at 555-867-5309.
TTS     Call me at 5 ... 5 ... 5 ... 8 ... 6 ... 7 ... 5 ... 3 ... 0 ... 9.

model   See [our site](https://example.com/hours) for `opening_hours`.
TTS     See our site https://example.com/hours for opening underscore hours.

model   The total is $12.50.
TTS     The total is $12.50.
```

The third pair shows the limit. Nobody wants to hear a web address. Some things are better prevented
than repaired, so the system prompt in `main.py` tells the model that its words are read aloud.

A processor sees one piece at a time, usually a sentence, and cannot fix anything that spans two. If
one raises an exception, EasyCat logs it and uses the text as it was. The agent's history keeps the
original.

## When the agent fails

Models time out and APIs return errors. By default the caller then hears **nothing**. The error is
in the journal, and the caller says "hello?" into a silent line. One setting changes that, and
`main.py` uses it:

```python
config = EasyConfig(
    agent=workflow,
    on_agent_failure="Sorry, I lost my train of thought. Could you say that again?",
)
```

It is spoken only if nothing of the reply has been spoken yet. You can also pass a function that
gets the exception and returns the sentence.

EasyCat gives up on an agent after 30 seconds, which is far longer than a caller will wait. If yours
calls something slow, choose a shorter limit:

```python
from easycat.timeouts import TimeoutConfig

config = EasyConfig(agent=workflow, timeouts=TimeoutConfig(agent_timeout=8))
```

## How EasyCat does it

`EasyConfig(agent=...)` looks at the object you pass and picks the bridge. `MyWorkflow` has a method
called `on_user_turn`, so it gets `GenericWorkflowBridge`. Whatever you pass, the session on the
other side sees the same thing: text that arrives in pieces, and methods to cancel, repair and
reset.

| You have | Pass as `agent=` | Left for you |
|---|---|---|
| An agent built with the OpenAI Agents SDK, PydanticAI, LangChain, LangGraph or LlamaAgents | the framework's object | nothing; its bridge streams and handles the history |
| A server with a Responses API | its URL | the server keeps the conversation |
| Your own loop around a model | an object with `on_user_turn` | `apply_interruption` |
| A function from text to text | an object with `run` | living with the delay, keeping a history |
| A framework of your own | a subclass of `BridgeTemplate` | translating its events and its state |

Start at the top. If your team already uses one of those frameworks, there is no reason to rewrite
the agent for voice. The [agent bridges page](../../using-easycat/05-agent-bridges/) compares them,
and [writing a custom agent bridge](../../extending/agent-bridge.md) covers the last row. If your
framework has its own agent class, `register_agent_detector(matches, build_bridge)` teaches
`EasyConfig` to recognise it.

### Tools on an MCP server

Some tools do not live in your program but on a server that speaks MCP, the Model Context Protocol. An
agent built with the OpenAI Agents SDK gets them from one more setting:

```python
config = EasyConfig(
    agent=agent,
    mcp_servers=["stdio:///path/to/mcp-server", "sse://localhost:4000/sse"],
)
```

The first address is a program that EasyCat starts, the second a server that is already running.
EasyCat opens both when the session starts, adds their tools to the agent's own, and closes them when
the session stops. PydanticAI agents take the same setting, with `http://` instead of `sse://`. A
class like `MyWorkflow` only receives the addresses, in `recorder.context.mcp_servers`, and has to
connect by itself. The other frameworks ignore the setting and want their MCP tools configured in the
framework. The [reference](../../reference/easyconfig.md#mcp-servers) has the details.

### The configure_runtime contract

You can skip this unless you write a full bridge. `EasyConfig` has settings that belong to the
agent: `mcp_servers`, a model name, an API key. A bridge that wants them offers this method:

```python
def configure_runtime(
    self,
    *,
    mcp_servers: list[str] | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> None: ...
```

`None` means "leave it as it is". The `mcp_servers` list holds the servers of this session and
nothing else. Let it replace the servers that an earlier session set, so that an empty list clears
them. Never remove the ones that the bridge or its agent was built with.

A second method, `use_session_actions(self, actions)`, gets the `SessionActions` of the session, or
`None`. `OpenAIAgentsBridge` hands them to its tools as `ctx.context`.

Both methods are optional, and for that reason they are not in the `AgentBridge` protocol: EasyCat
checks bridges with `isinstance`, which would reject every bridge without them.

## Try breaking it

1. In `barge_in_probe.py`, let the model write faster: set `SECONDS_PER_WORD` to `0.01`. Predict all
   four columns for `run()` and for `on_user_turn`, then run it.
2. In `main.py`, rename `apply_interruption` to something else. Interrupt a long answer and ask
   "what was the last thing you told me?".
3. Make `on_user_turn` raise an exception for the word "potato". Say it once with `on_agent_failure`
   and once without.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You have one good bot, on one computer, for one caller. [Chapter 15](../15-operate-in-production/)
puts many callers into one process, where a mistake in one call can silence all the others.

## What changed in the code

Compared with chapter 13's `main.py`:

- The provider and transport choices are gone. This script always uses your microphone and OpenAI.
- `MyWorkflow` replaces the `Agent` from the OpenAI Agents SDK. It keeps the message list, streams
  from the API and corrects its history.
- `SessionActions` is a queue shared by the agent and the session. The agent asks for a hang-up
  there.
- `output_processors` and `on_agent_failure` are new settings on the same `EasyConfig`.
- The script creates the OpenAI client itself, so it also closes it, after the session has stopped.

<!-- BEGIN auto:diff prev=13-swap-providers-and-transports src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>13-swap-providers-and-transports/main.py</code></summary>

```diff
--- docs/teaching/13-swap-providers-and-transports/main.py
+++ docs/teaching/14-bring-your-own-agent/main.py
@@ -1,38 +1,19 @@
-"""Chapter 13 — swap providers and transports.
-
-One bot, two choices on the command line:
-
-    --provider-mix openai            OpenAI Realtime STT + OpenAI TTS
-    --provider-mix deepgram-eleven   Deepgram STT + ElevenLabs TTS
-
-    --transport local                your microphone and speaker
-    --transport webrtc               a browser tab
-    --transport twilio               a phone call
-
-Start with the local transport and change only the providers:
-
-    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
-        --provider-mix openai --transport local
-    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
-        --provider-mix deepgram-eleven --transport local
-
-Then keep the providers and change the transport. Open
-http://localhost:8080/webrtc_client.html once this is running:
-
-    uv run python docs/teaching/13-swap-providers-and-transports/main.py \\
-        --provider-mix openai --transport webrtc
-
-A phone call also needs a public address and a webhook that points Twilio at this
-process. `examples/twilio_app.py` has both; read it before you try `--transport twilio`.
+"""Chapter 14 — bring your own agent.
+
+Chapter 13 handed EasyCat an agent built with the OpenAI Agents SDK. This script uses
+the same audio pipeline with a plain Python class as the agent. The class:
+
+1. streams its reply, so the first sentence can be spoken while the rest is written;
+2. stops writing when the caller interrupts, and corrects its own history afterwards;
+3. hangs up when the caller says goodbye, after the farewell has been spoken.
+
+Three output processors also adjust each piece of text just before the TTS reads it.
+
+    uv run python docs/teaching/14-bring-your-own-agent/main.py

 Dependencies:
     uv sync --extra quickstart --group dev
-    For deepgram-eleven: --extra deepgram --extra elevenlabs
-    For WebRTC: --extra browser
-    For Twilio: --extra twilio
-    OPENAI_API_KEY (always)
-    DEEPGRAM_API_KEY, ELEVENLABS_API_KEY (for the deepgram-eleven mix)
-    TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN (for the twilio transport)
+    export OPENAI_API_KEY=...
     uv run easycat doctor
     uv run easycat doctor --env-file .env         # if keys live in .env
     uv run easycat doctor --env-file .env --json  # for parseable checks
@@ -41,18 +22,28 @@

 from __future__ import annotations

-import argparse
 import asyncio
 import os
 import shlex
 import time
+from collections.abc import AsyncIterator
 from pathlib import Path
-
+from typing import TYPE_CHECKING
+
+from easycat.agents.base import AgentRecorder
 from easycat.bundles import export_debug_bundle
+from easycat.cancel import CancelToken
 from easycat.config import EasyConfig, create_session
 from easycat.helpers import attach_runtime_feedback, wait_for_shutdown_signal
+from easycat.session.actions import EndCallAction, SessionActions
+from easycat.text import MarkdownStripProcessor, default_pronunciation_processors
+from easycat.text.processors import LLMOutputProcessor
 from easycat.transports import LocalTransportConfig

+if TYPE_CHECKING:
+    from openai import AsyncOpenAI
+
+MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"


@@ -72,109 +63,174 @@
     )


-def build_agent() -> object:
-    """The same agent in every combination. It only ever sees text."""
-    from agents import Agent  # type: ignore[import-untyped]
-
-    return Agent(
-        name="assistant",
-        instructions="You are a helpful voice assistant. Keep replies brief.",
+def pronunciation_command(path: Path) -> str:
+    """List the exact text that was handed to the TTS."""
+    return shlex.join(
+        [
+            "uv",
+            "run",
+            "easycat",
+            "journal",
+            "grep",
+            str(_display_path(path)),
+            "--query",
+            "tts_payload_prepared",
+            "--json",
+        ]
     )


-def transport_config(name: str):
-    if name == "local":
-        return LocalTransportConfig()
-    if name == "webrtc":
-        # Needs `uv sync --extra browser --group dev`. The transport starts a small web
-        # server on 127.0.0.1:8080. It serves the demo page, and the page and this
-        # process use it to agree on how to exchange audio.
-        from easycat.transports import WebRTCTransportConfig
-
-        return WebRTCTransportConfig()
-    if name == "twilio":
-        # Needs `uv sync --extra twilio --group dev`. Twilio opens a WebSocket to this
-        # process for each call. `examples/twilio_app.py` shows the webhook that tells
-        # Twilio where to connect.
-        from easycat.transports.twilio import TwilioTransportConfig
-
-        return TwilioTransportConfig()
-    raise SystemExit(f"Unknown transport: {name}")
-
-
-def telephony_config(name: str):
-    """Let the bot hang up or transfer a real call. Only a phone line needs this."""
-    if name != "twilio":
-        return None
-    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
-    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "")
-    if not account_sid or not auth_token:
-        raise SystemExit("Twilio actions need TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN.")
-
-    from easycat import TelephonyConfig
-    from easycat.telephony import TwilioSessionActionConfig
-
-    return TelephonyConfig(
-        twilio_actions=TwilioSessionActionConfig(
-            account_sid=account_sid,
-            auth_token=auth_token,
+def build_output_processors() -> list[LLMOutputProcessor]:
+    """Turn text written for a screen into text written for a voice."""
+    return [
+        MarkdownStripProcessor(),
+        *default_pronunciation_processors(
+            name_pronunciations={"easycat": "ee zee cat"},
+            phone_ellipsis_count=1,
+        ),
+    ]
+
+
+class MyWorkflow:
+    """An agent with no framework: a message list and the OpenAI chat API."""
+
+    def __init__(self, client: AsyncOpenAI, actions: SessionActions) -> None:
+        self._client = client
+        self._actions = actions
+        self._history: list[dict] = [
+            {
+                "role": "system",
+                "content": (
+                    "You are a helpful voice assistant. Your words are read aloud, so write "
+                    "plain sentences without lists or links. Keep replies under two sentences."
+                ),
+            }
+        ]
+
+    async def on_user_turn(
+        self,
+        text: str,
+        *,
+        recorder: AgentRecorder,  # naming this parameter selects deep mode
+        cancel_token: CancelToken | None,
+    ) -> AsyncIterator[str]:
+        self._history.append({"role": "user", "content": text})
+
+        # A keyword check keeps the example short. A real agent would use a tool call.
+        if any(w in text.lower() for w in ("bye", "hang up", "goodbye")):
+            # This only queues the request. EasyCat hangs up after the farewell has been
+            # spoken. no_interrupt=True: talking over the farewell does not cancel it.
+            self._actions.enqueue(
+                EndCallAction(reason="user requested hang-up", no_interrupt=True)
+            )
+            reply = "Sure, ending the call. Goodbye."
+            self._history.append({"role": "assistant", "content": reply})
+            yield reply
+            return
+
+        stream = await self._client.chat.completions.create(
+            model=MODEL,
+            reasoning_effort="none",
+            messages=self._history,
+            stream=True,
         )
-    )
-
-
-def provider_mix(name: str) -> dict:
-    """Name the STT and TTS. `EasyConfig` turns each string into a provider config."""
-    if name == "openai":
-        # "openai" alone would pick the batch STT, which starts work after you stop talking.
-        return {"stt": "openai-realtime", "tts": "openai"}
-    if name == "deepgram-eleven":
-        if not os.getenv("DEEPGRAM_API_KEY") or not os.getenv("ELEVENLABS_API_KEY"):
-            raise SystemExit("deepgram-eleven mix needs DEEPGRAM_API_KEY + ELEVENLABS_API_KEY.")
-        return {"stt": "deepgram/nova-2", "tts": "elevenlabs"}
-    raise SystemExit(f"Unknown provider mix: {name}")
+        full = ""
+        try:
+            async with stream as response_stream:
+                async for chunk in response_stream:
+                    if cancel_token is not None and cancel_token.is_cancelled:
+                        break
+                    delta = chunk.choices[0].delta.content or ""
+                    if not delta:
+                        continue
+                    full += delta
+                    yield delta
+        finally:
+            # This also runs when EasyCat closes the generator after a barge-in. Store what
+            # was written; apply_interruption then cuts it back to what was heard.
+            if full:
+                self._history.append({"role": "assistant", "content": full})
+
+    def apply_interruption(self, delivered_text: str) -> None:
+        """EasyCat calls this after a barge-in with the text the caller heard."""
+        suffix = "..." if delivered_text else ""
+        self.replace_last_assistant_text(f"{delivered_text}{suffix}")
+
+    def replace_last_assistant_text(self, text: str) -> None:
+        """Change the last reply, unless the caller has spoken since."""
+        for message in reversed(self._history):
+            if message["role"] == "assistant":
+                message["content"] = text
+                return
+            if message["role"] == "user":
+                # Nothing was written for this turn. Leave the previous reply alone.
+                return
+
+    def snapshot_state(self) -> dict[str, object]:
+        """Choose what a debug bundle may contain about this agent: counts, no words."""
+        last_assistant = next(
+            (
+                str(message["content"])
+                for message in reversed(self._history)
+                if message["role"] == "assistant"
+            ),
+            "",
+        )
+        return {
+            "message_count": len(self._history),
+            "history_roles": [str(message["role"]) for message in self._history],
+            "last_assistant_chars": len(last_assistant),
+            "session_action_pending": self._actions.has_pending,
+        }


 async def main() -> None:
-    ap = argparse.ArgumentParser()
-    ap.add_argument("--provider-mix", choices=("openai", "deepgram-eleven"), default="openai")
-    ap.add_argument("--transport", choices=("local", "webrtc", "twilio"), default="local")
-    args = ap.parse_args()
+    from openai import AsyncOpenAI

     if not os.getenv("OPENAI_API_KEY"):
         raise SystemExit("Set OPENAI_API_KEY.")

-    tag = f"{args.provider_mix}-{args.transport}"
-    print(f"=== {tag} ===")
-
-    mix = provider_mix(args.provider_mix)
-    config = EasyConfig(
-        agent=build_agent(),
-        transport=transport_config(args.transport),
-        telephony=telephony_config(args.transport),
-        debug="light",  # keep a journal in memory so there is something to export
-        **mix,
-    )
-    session = create_session(config)
-    attach_runtime_feedback(session)
-
+    # This script created the client, so this script closes it, after the session.
+    async with AsyncOpenAI() as client:
+        actions = SessionActions()  # the workflow adds requests, the session runs them
+        workflow = MyWorkflow(client, actions)
+
+        config = EasyConfig(
+            agent=workflow,  # EasyCat finds on_user_turn and wraps it in a bridge
+            transport=LocalTransportConfig(),
+            stt="openai-realtime",
+            tts="openai",
+            on_agent_failure="Sorry, I lost my train of thought. Could you say that again?",
+            output_processors=build_output_processors(),
+            session_actions=actions,
+            debug="light",
+        )
+        session = create_session(config)
+        attach_runtime_feedback(session)
+
+        try:
+            async with session:
+                print("Talk to your custom agent. Say 'goodbye' to have it hang up.\n")
+                await wait_for_shutdown_signal(session)
+        finally:
+            # The session has stopped by now, but its journal can still be read.
+            RUNS_DIR.mkdir(exist_ok=True)
+            path = RUNS_DIR / f"ch14-bridge-{int(time.time())}.bundle"
+            try:
+                export_debug_bundle(session, path, overwrite=True)
+                print(f"Wrote bundle → {_display_path(path)}")
+                human_command, json_command = measurement_commands(path)
+                print("Measure it with:")
+                print(f"  {human_command}")
+                print(f"  {json_command}")
+                print("See the exact text the TTS was given with:")
+                print(f"  {pronunciation_command(path)}")
+            except Exception as exc:  # noqa: BLE001 — teaching script
+                print(f"(no bundle written: {exc})")
+
+
+if __name__ == "__main__":
     try:
-        async with session:
-            print("Session started. Talk (or connect a client).  Ctrl-C to stop.\n")
-            await wait_for_shutdown_signal(session)
-    finally:
-        # The session has stopped by now, but its journal can still be read.
-        RUNS_DIR.mkdir(exist_ok=True)
-        path = RUNS_DIR / f"ch13-{tag}-{int(time.time())}.bundle"
-        try:
-            export_debug_bundle(session, path, overwrite=True)
-            print(f"Wrote bundle → {_display_path(path)}")
-            human_command, json_command = measurement_commands(path)
-            print("Measure it with:")
-            print(f"  {human_command}")
-            print(f"  {json_command}")
-        except Exception as exc:  # noqa: BLE001 — teaching script
-            print(f"(no bundle written: {exc})")
-
-
-if __name__ == "__main__":
-    asyncio.run(main())
+        asyncio.run(main())
+    except KeyboardInterrupt:
+        pass
```

</details>
<!-- END auto:diff -->
