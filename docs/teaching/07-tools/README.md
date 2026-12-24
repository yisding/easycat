# Chapter 7 — Tools, Mid-stream

<!-- BEGIN auto:navigation -->
**Progress: 8 of 16** · [← Chapter 6 — Streaming Agent + Sentence TTS](../06-streaming-agent/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md) · [Chapter 8 — Smart-turn →](../08-smart-turn/)
<!-- END auto:navigation -->

> Let the model look things up, find out why that makes the bot go quiet, and decide what the user
> hears in the meantime.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 5 — The Blocking Agent (optional, one minute)</summary>

Answer from memory, then run the check:

End silence and STT take 650 ms. The model starts writing after 400 ms and then writes 50
tokens a second. The voice needs 250 ms to start. If the bot waits for the whole reply, how
long is the silence for a 5-token reply, and for a 150-token one?

```bash
uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## Ask it about the weather

Ask chapter 6's bot "What's the weather in Tokyo?" and it has a problem. The model was trained some
time ago and has no window to look out of. It will tell you that it doesn't know, or, worse, make
something up.

What it needs is a **tool**: a function in your program that the model can ask you to run. This
chapter's bot has two. `get_weather(city)` pretends to call a weather service and takes about 1.5
seconds. `set_timer(minutes)` takes 50 ms.

Now the bot can answer, and it has a new problem. You ask about Tokyo, and then there is nothing for
almost three seconds. The last chapter's trick does not help. It started speaking as soon as the
first sentence was written, but here the model cannot write any sentence until the weather has
arrived.

In a chat window you would see a spinner. On a phone, people say "hello?"

## Where the silence comes from

The model cannot run your function. All it can do is write. So a question that needs a tool takes
two calls to the model, with your code in between:

1. You send the question, together with a description of the tools. The model writes a request
   instead of an answer: `get_weather({"city": "Tokyo"})`.
2. Your program runs the function.
3. You send everything again, this time with the result added. Now the model writes "It is sunny and
   seventeen degrees in Tokyo."

Each of the two calls has to read its whole prompt and get started, so you pay for the time to first
token twice. With the same made-up speeds as in chapter 6:

```text
  model call 1, asks for the tool     540 ms
  the tool runs                      1500 ms
  model call 2, writes the answer     580 ms
  the voice starts                    250 ms
  ------------------------------------------
  silence after the transcript       2870 ms
```

The tool is only half of it. If the weather service answered instantly, the user would still wait
1,370 ms. The same bot answers "What is the capital of France?" in 790.

## Prerequisites

- [Chapter 6](../06-streaming-agent/), for the queue between the model and the voice.
- `uv sync --extra quickstart --extra deepgram --group dev`
- `OPENAI_API_KEY` and `DEEPGRAM_API_KEY`. Check them with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if they live in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below. A script can read the
  result of `uv run easycat doctor --env-file .env --json`.
- Live runs may incur charges and send your audio and transcripts to those providers:
  review your billing and usage limits and their provider data-handling policies, and use
  non-sensitive test content.

## Run it

Wear headphones. First hear the problem. This version waits for the tool in silence:

```bash
uv run python docs/teaching/07-tools/blocking_tool.py
```

Ask "What's the weather in Tokyo?" and count. Then run the real one and ask again:

```bash
uv run python docs/teaching/07-tools/main.py
```

This time the bot says "Let me check." before it answers. Now say "Set a timer for ten minutes."
This time there is no "Let me check." The next section explains why.

Without a microphone or a key, you can draw both versions. The model, the voice and the tool are
fakes with fixed speeds, and everything between them is this chapter's code:

```bash
uv run python docs/teaching/07-tools/tool_timeline_probe.py --draw
```

## Say something while you wait

A person in a shop does this without thinking. You ask whether they have your size, and they say
"let me check" on their way to the shelf. It tells you that they heard you and that an answer is
coming. A line like that is called a **filler**.

Here is what the user hears for the 1.5 second tool, without and with one. One column is 100 ms.
`1` and `2` are the two model calls, `t` is the tool, `_` is silence, `f` is the filler and `A` is
the answer:

```text
no filler
  seconds       0         1         2         3         4         5         6
  model works   11111               222222
  tool runs          ttttttttttttttt
  you hear      _____________________________AAAAAAAAAAAAAAAAAAAAAAAAAAAA

filler after 300 ms
  seconds       0         1         2         3         4         5         6
  model works   11111               222222
  tool runs          ttttttttttttttt
  you hear      ___________fffffffff_________AAAAAAAAAAAAAAAAAAAAAAAAAAAA
```

Look at where the `A`s begin. The answer comes at the same moment in both. The filler has not made
anything faster. It has split one silence of 2.9 seconds into two of about one second each. That is
worth having: in [one study](https://arxiv.org/pdf/2507.22352) of voice agents, natural spoken
fillers made long waits feel shorter, while icons and sound effects did not.

### When not to say it

The bot does not know in advance how long a tool will take. So `run_tools` starts the tool and
watches the clock. If the tool has finished within 300 ms, nothing is said. If not, one line goes
into the speech queue. That is why "Set a timer for ten minutes", at 50 ms, gets its answer directly.

This is the heart of it, shortened:

```python
running = [tasks.create_task(call_tool(call, journal)) for call in calls]
_, unfinished = await asyncio.wait(running, timeout=0.3)
if unfinished and not already_talking:
    await speech_queue.put(Speech("Let me check.", ...))
```

`asyncio.wait` does not cancel anything when the time is up. It returns, and the tools keep running.
`already_talking` covers the case where the model said something itself before it asked for the tool,
such as "Let me look that up for you." A second "Let me check." right after that would sound silly.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** A tool takes 50, 500, 1,500 or 4,000 ms, and the bot says `Let me check.` if it
> has waited 300 ms. In which cases does the answer itself come sooner? When is the user still
> left in silence for seconds?
>
> ```bash
> uv run python docs/teaching/07-tools/tool_timeline_probe.py
> ```
>
> **Look for:** the answer never comes sooner, and at 500 ms it comes 87 ms later; the 4,000 ms
> tool leaves 3,413 ms of silence after the filler.
>
> **Then explain:** The 50 ms tool still leaves 1,420 ms of silence. Say where that time goes.
<!-- END auto:offline-checkpoint -->

### How long should it be?

The filler and the answer share one voice, and the answer has to wait until the filler has been
said. In the 500 ms case, "Let me check." is still playing for 87 ms after the answer is ready.
Nobody notices that. Now try a friendlier line:

```bash
uv run python docs/teaching/07-tools/tool_timeline_probe.py --draw --filler "Let me look up the latest weather for you, this will only take a moment."
```

It takes almost five seconds to say. The answer to the 500 ms lookup was ready after 1.9 seconds,
and the user hears it after 5.9. A filler should be short. OpenAI's guide to prompting voice models
also asks for [one short sentence](https://platform.openai.com/docs/guides/realtime-models-prompting)
here.

The opposite problem shows in the 4 second case. "Let me check." is over after two seconds, and then
the line is dead for another 3.4. A tool that slow needs a second line later on, such as "Still
looking." Exercise 2 adds it.

### Other ways to cover the wait

| What you do | Good | Less good |
|---|---|---|
| the prompt says "tell the user before you look something up" | fits the question: "Let me look up Tokyo." | the model does not do it every time |
| your code says a line after a timer, as here | happens every time the tool is slow | the same words over and over, unless you keep a few to choose from |
| a quiet sound, such as typing | the answer can cut it off at any moment | did not make the wait feel shorter in the study above |
| a faster tool: a cache, a nearer server, a smaller query | the only one that brings the answer sooner | more work |

## Measure the answer, not the filler

With the filler, `main.py` prints lines like these. The numbers are the ones from the drawing:

```text
  tool: get_weather({"city": "Tokyo"}) took 1500 ms
  (turn gap: 1090 ms — STT final → first audio accepted)
  (answer gap: 2870 ms — STT final → first audio of the answer)
```

The turn gap ends at the first sound, whatever that sound is. Without the filler it was 2,870 ms, so
on a chart of turn gaps, adding "Let me check." looks like a bot that became 1.8 seconds faster. The
user got the weather at the same moment as before.

Both numbers are useful, for different questions. The turn gap tells you how long it took until the
user heard anything. The **answer gap** tells you how long it took until they got what they asked
for. If you watch only the first one, a bot that says "hmm" at once after every question gets a
perfect score.

Neither number shows the 3.4 dead seconds in the middle of the 4 second case. For that you need the
timeline. To draw the ones from your own turns, give the probe the bundle that `main.py` saved:

```bash
uv run python docs/teaching/07-tools/tool_timeline_probe.py --bundle PATH
```

## How a tool call arrives

The reply still streams in small pieces, and there are now two kinds. Some pieces are text, which is
meant for the voice. Others are parts of a tool call, which is meant for your program. The arguments
come a few characters at a time:

```text
get_weather    {"     city     ":      "     Tokyo     "}
```

You cannot run the tool halfway through, because `{"city": "To` is not valid JSON and Tokyo might
still turn into Toronto. So <!-- auto:linkhash src=main.py symbol=stream_one_pass -->[`stream_one_pass`](./main.py#L166-L198)
collects the pieces until the stream ends:

```python
async for chunk in stream:
    delta = chunk.choices[0].delta
    if delta.content:  # for the voice
        ready, buffer = split_at_sentence_boundaries(buffer + delta.content)
        await say(speech_queue, ready, llm_pass)
    for piece in delta.tool_calls or []:  # for the program
        call = calls.setdefault(piece.index, {"id": "", "name": "", "arguments": ""})
        ...
        call["arguments"] += piece.function.arguments or ""
```

Keep the two apart carefully. If a tool call ever ends up in the speech queue, the bot reads curly
brackets to your customer. The other direction matters too. One reply can hold both text and a tool
call, so the text has to be spoken even though a tool call follows.

After the tools have run, the model is asked again, and it may ask for another tool. "Set a timer
for as many minutes as it is degrees in Tokyo" needs the weather before it can set the timer. That
is why <!-- auto:linkhash src=main.py symbol=run_agent_streaming -->[`run_agent_streaming`](./main.py#L265-L315)
is a loop, which ends when the model answers without asking for a tool:

```python
while calls is None or calls:
    said, calls = await stream_one_pass(client, messages, speech_queue, llm_pass)
    if calls:
        messages.append(...)  # what the model asked for
        messages += await run_tools(calls, ...)  # what came back
```

A model can get stuck asking for the same tool again and again, with a silent user on the line. After
three rounds the script sends `tool_choice="none"`, which leaves the model no choice but to talk.

## When a tool goes wrong

Weather services go down. In a text program you would raise an exception and look at the traceback.
In a call, an exception that nobody catches means that the bot falls silent and stays silent.

So <!-- auto:linkhash src=main.py symbol=call_tool -->[`call_tool`](./main.py#L201-L240) never raises. If
the tool crashes, does not exist, gets arguments that make no sense, or takes longer than 8 seconds,
the model receives this as the result:

```text
This tool did not work. Tell the user you could not do it.
```

The model turns it into something like "Sorry, I can't get the weather right now." The real error
goes into the journal. Don't put it into the message, because the model may read it out, server
names and all.

Three more things are worth knowing before you write a tool for a voice bot:

- **Never block the event loop.** An `async def` tool that calls `time.sleep` or `requests.get`
  stops the whole program while it waits, including the filler and the voice. Use an async
  client, or run the slow function with `asyncio.to_thread`.
- **A timeout does not undo anything.** If a booking request takes 9 seconds, this script gives up
  after 8, and the table may still get booked. When the user then says "try again", you book a
  second one. Give every booking an ID so that the second request can be recognised, and for
  anything expensive have the bot ask "Shall I book it?" first.
- **Return something that can be said.** `Tokyo: sunny, 17 degrees Celsius.` is easy for the model to
  repeat. A page of JSON costs reading time in the second model call, and with bad luck the bot
  reads out a station ID.

## A lookup, or something that happens to the call?

Say goodbye to a bot that can hang up. If hanging up were an ordinary tool, it would run in the
middle of the turn, like the weather. The line would be dead before the bot had said "Goodbye!"

So there are two kinds of thing a model can ask for:

| The user says | What the bot needs | When it should run |
|---|---|---|
| "What's the weather in Tokyo?" | the result, before it can answer | at once |
| "That's all, bye." | nothing back | after "Goodbye!" has been played |
| "Can I talk to a person?" | nothing back | after "I'll connect you." has been played |

The first is a tool. EasyCat calls the other two **session actions**. The agent puts them into a queue,
and EasyCat carries them out at the end of the reply. Hanging up, transferring and pressing keys on the
phone line wait longest, until the caller has heard the last word, because each of them would cut off
whatever is still playing. [Chapter 9](../09-interruption/) explains how EasyCat can tell. This script
lists the actions it knows:

```bash
uv run python docs/teaching/07-tools/action_catalog.py
```

`core_supported: false` means that EasyCat cannot do it alone. Transferring a call or sending a text
message needs a phone provider connected to it.

## How EasyCat does it

| This chapter | EasyCat | What that prevents |
|---|---|---|
| our own loop: model, tools, model | your agent framework runs that loop. EasyCat only listens to it, through an adapter called a *bridge* (`integrations/agents/`) | writing your tools a second time for voice |
| text and tool pieces kept apart by hand | the bridge labels every event, and only text goes to the voice (`session/_streaming.py`) | JSON read out loud |
| `tool.call.started` and `tool.call.result` in the journal | `tool_call_started` and `tool_call_result` in the journal, and `session.on(ToolCallStarted, ...)` and `session.on(ToolCallResult, ...)` for your own code | a slow turn that nobody can explain |
| 8 seconds for each tool | 30 seconds for the whole agent run, by default (`TimeoutConfig.agent_timeout`). A limit for a single tool is up to you | a caller waiting on a stuck service |
| a failed tool becomes text for the model | agent frameworks do much the same. If the agent itself fails, `EasyConfig(on_agent_failure="Sorry, ...")` says a line of your choice | a crash that the caller hears as silence |
| a filler after 300 ms | **EasyCat has none.** The user hears what the agent writes, and nothing else | nothing: this one is yours to add |

The last row deserves a plain warning. When you move an agent from a chat window to EasyCat, its
slow tools become silence, and nothing tells you. Start with the prompt: "Before you look something
up, say so in a few words." EasyCat speaks that sentence while the tool runs. The
[feature guide](../../using-easycat/04-tools-actions/) shows it with a real agent.

There is one more difference. This chapter's bot is still deaf while it works. EasyCat listens all
the time, and when the user speaks while a tool is running, it cancels the turn. What that does to
your tool depends on how you wrote it:

- An `async def` tool is stopped at its next `await`.
- Work inside `asyncio.shield` or in a thread runs to its end, and nobody hears the result.
- Whatever the tool has already done stays done.

If a booking must not be cut in half, send it inside `asyncio.shield`. Make it safe to ask twice as
well, as with the timeout above, because the user never heard whether it worked.

## Try breaking it

- **Ask "What's the weather in Tokyo and in Paris?"** Two tools run side by side. You should hear one
  filler and wait 1.5 seconds, not 3.
- **Change `await asyncio.sleep(1.5)` in `get_weather` to `time.sleep(1.5)`.** The tool takes just as
  long, and the filler never comes.
- **Put `raise RuntimeError("station 7 is down")` into `get_weather`.** Listen to what the bot says.
  Then find the real error in the bundle.
- **Ask it to set a timer for as many minutes as it is degrees in Tokyo.** Count the model calls in
  the bundle: the `stage.agent.execute` records.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## What's next

You have now shortened or covered every wait after the transcript arrives. The one before it has not
changed since chapter 4: the bot listens to half a second of silence after every sentence, only to
make sure that you are done. [Chapter 8](../08-smart-turn/) replaces part of that wait with a guess.

## What changed in the code

- `get_weather` and `set_timer`, and `TOOLS`, which describes them to the model.
- `run_agent_streaming` calls the model in a loop. `stream_one_pass` is one call, `run_tools` is one
  round of tools with the filler timer, and `call_tool` turns every failure into a sentence.
- The queue now holds `Speech` items instead of plain text, so that every piece knows whether it is a
  filler and which model call it belongs to.
- The drain notes when each of them was first heard, and `run_turn` works out the answer gap.
- `blocking_tool.py` runs the same program with `--no-filler`.

<!-- BEGIN auto:diff prev=06-streaming-agent src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>06-streaming-agent/main.py</code></summary>

```diff
--- docs/teaching/06-streaming-agent/main.py
+++ docs/teaching/07-tools/main.py
@@ -1,13 +1,16 @@
-"""Chapter 6 — Streaming agent + sentence-boundary TTS.
-
-Chapter 5 waited for the whole reply before it spoke. This version reads the
-reply as the model writes it and hands each sentence to the voice as soon as it is
-complete, so a long answer starts playing while the model is still writing it.
-
-    uv run python docs/teaching/06-streaming-agent/main.py
-
-``overlap_probe.py --draw`` shows the overlap without a key or microphone, and
-``measure_start.py`` measures it in the bundle this script saves.
+"""Chapter 7 — Tools, mid-stream.
+
+Chapter 6's pipeline with two tools the model can call:
+
+- ``get_weather(city)`` takes about 1.5 seconds.
+- ``set_timer(minutes)`` takes about 50 milliseconds.
+
+If a tool has not answered after 300 ms, the bot says "Let me check." while it waits.
+
+    uv run python docs/teaching/07-tools/main.py
+    uv run python docs/teaching/07-tools/main.py --no-filler
+
+``tool_timeline_probe.py --draw`` shows the same turns without a key or microphone.

 Dependencies:
     uv sync --extra quickstart --extra deepgram --group dev
@@ -23,11 +26,15 @@

 import asyncio
 import collections
+import json
 import os
+import random
+import sys
 import time
 import types
 from contextlib import AsyncExitStack
 from pathlib import Path
+from typing import NamedTuple

 from openai import AsyncOpenAI

@@ -56,7 +63,63 @@
 PREROLL_FRAMES = 23  # 23 x 20 ms = 460 ms of audio kept from *before* VAD fires
 MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"
-SESSION_ID = f"ch06-streaming-{int(time.time())}"
+NO_FILLER = "--no-filler" in sys.argv
+SESSION_ID = f"ch07-{'no-filler' if NO_FILLER else 'tools'}-{int(time.time())}"
+
+FILLER = "Let me check."  # under a second of speech
+FILLER_AFTER_S = None if NO_FILLER else 0.3  # None: wait for the tool, however long
+TOOL_TIMEOUT_S = 8.0  # then stop waiting and say so
+MAX_TOOL_ROUNDS = 3  # after this many, the model has to answer
+
+# ── Demo tools ────────────────────────────────────────────────────
+
+
+async def get_weather(city: str) -> str:
+    await asyncio.sleep(1.5)
+    return f"{city}: {random.choice(['sunny', 'cloudy', 'rainy'])}, 17 degrees Celsius."
+
+
+async def set_timer(minutes: int) -> str:
+    await asyncio.sleep(0.05)
+    return f"Timer set for {minutes} minutes."
+
+
+TOOL_IMPLS = {"get_weather": get_weather, "set_timer": set_timer}
+TOOLS = [
+    {
+        "type": "function",
+        "function": {
+            "name": "get_weather",
+            "description": "Get the current weather for a city.",
+            "parameters": {
+                "type": "object",
+                "properties": {"city": {"type": "string"}},
+                "required": ["city"],
+            },
+        },
+    },
+    {
+        "type": "function",
+        "function": {
+            "name": "set_timer",
+            "description": "Set a timer for a number of minutes.",
+            "parameters": {
+                "type": "object",
+                "properties": {"minutes": {"type": "integer"}},
+                "required": ["minutes"],
+            },
+        },
+    },
+]
+
+
+class Speech(NamedTuple):
+    """One piece of text for the voice, and where it came from."""
+
+    text: str
+    llm_pass: int  # which model call it belongs to
+    kind: str = "reply"  # "filler" for the line that covers a slow tool
+    tool_call_id: str | None = None


 class MiniTurnDetector:
@@ -93,99 +156,202 @@
                 self._preroll.append(chunk)


-async def stream_sentences_to_tts(
+async def say(speech_queue: asyncio.Queue[Speech | None], text: str, llm_pass: int) -> None:
+    """Queue model text for the voice, unless nothing speakable is left of it."""
+    spoken = strip_markdown(text).strip()
+    if spoken:
+        await speech_queue.put(Speech(spoken, llm_pass))
+
+
+async def stream_one_pass(
     client: AsyncOpenAI,
-    user_text: str,
-    sentence_queue: asyncio.Queue[str | None],
-    journal: InMemoryRingBuffer,
-) -> None:
-    """Read the reply as the model writes it; queue each sentence once complete."""
+    messages: list[dict],
+    speech_queue: asyncio.Queue[Speech | None],
+    llm_pass: int,
+) -> tuple[str, list[dict]]:
+    """Make one model call. Speak its text as it arrives and collect its tool calls."""
     stream = await client.chat.completions.create(
         model=MODEL,
         reasoning_effort="none",
-        messages=[
-            {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
-            {"role": "user", "content": user_text},
-        ],
+        messages=messages,
+        tools=TOOLS,
+        # On the last pass the model may only talk, so a turn always ends in speech.
+        tool_choice="none" if llm_pass > MAX_TOOL_ROUNDS else "auto",
         stream=True,
     )
-
-    buffer = ""
-    first_token_t: float | None = None
+    said = buffer = ""
+    calls: dict[int, dict] = {}
     async for chunk in stream:
-        delta = chunk.choices[0].delta.content or ""
-        if not delta:
-            continue
-        if first_token_t is None:
-            first_token_t = time.monotonic()
-            journal.append(
-                kind=JournalRecordKind.EVENT,
-                name="agent.first_token",
-                session_id=SESSION_ID,
-                data={"stage": "agent", "t_ms": first_token_t * 1000},
-            )
-        buffer += delta
-
-        # ``ready`` holds any complete sentences at the front of the buffer.
-        # The unfinished rest stays in ``buffer`` until more text arrives.
-        ready, buffer = split_at_sentence_boundaries(buffer)
-        if ready.strip():
-            spoken = strip_markdown(ready).strip()
-            if spoken:
-                await sentence_queue.put(spoken)
-                journal.append(
-                    kind=JournalRecordKind.EVENT,
-                    name="agent.sentence",
-                    session_id=SESSION_ID,
-                    data={"stage": "agent", "text": spoken, "t_ms": time.monotonic() * 1000},
-                )
-
-    # The model may stop without a final full stop. Say what is left.
-    if buffer.strip():
-        spoken = strip_markdown(buffer).strip()
-        if spoken:
-            await sentence_queue.put(spoken)
+        delta = chunk.choices[0].delta
+        if delta.content:
+            said += delta.content
+            ready, buffer = split_at_sentence_boundaries(buffer + delta.content)
+            await say(speech_queue, ready, llm_pass)
+        # A tool call arrives in pieces: the id and name first, then the
+        # arguments a few characters at a time. ``index`` says which call.
+        for piece in delta.tool_calls or []:
+            call = calls.setdefault(piece.index, {"id": "", "name": "", "arguments": ""})
+            call["id"] += piece.id or ""
+            call["name"] += piece.function.name or ""
+            call["arguments"] += piece.function.arguments or ""
+    await say(speech_queue, buffer, llm_pass)
+    return said, list(calls.values())
+
+
+async def call_tool(call: dict, journal: InMemoryRingBuffer) -> str:
+    """Run one tool. Whatever goes wrong comes back as text the model can explain."""
+    started_t = time.monotonic()
     journal.append(
         kind=JournalRecordKind.EVENT,
-        name="agent.done",
+        name="tool.call.started",
         session_id=SESSION_ID,
-        data={"stage": "agent", "t_ms": time.monotonic() * 1000},
-    )
-    await sentence_queue.put(None)  # tells the drain there is nothing more to say
-
-
-async def drain_sentences_to_speaker(
-    tts, transport, sentence_queue: asyncio.Queue[str | None], journal: InMemoryRingBuffer
-) -> tuple[float | None, int, int]:
-    """Synthesise one sentence at a time and pass its audio to the speaker.
-
-    ``transport.send_audio`` puts a chunk in the playback queue and returns
-    at once. So this loop finishes *making* sentence 1 long before sentence 1
-    has finished *playing*, and starts on sentence 2 in the meantime.
-    """
-    first_audio_t: float | None = None
+        data={
+            "stage": "tool",
+            "name": call["name"],
+            "tool_call_id": call["id"],
+            "args": call["arguments"],
+            "t_ms": started_t * 1000,
+        },
+    )
+    error = None
+    try:
+        arguments = json.loads(call["arguments"] or "{}")
+        async with asyncio.timeout(TOOL_TIMEOUT_S):
+            result = str(await TOOL_IMPLS[call["name"]](**arguments))
+    except Exception as exc:  # noqa: BLE001 - unknown tool, bad arguments, crash, timeout
+        error = f"{type(exc).__name__}: {exc}"
+        result = "This tool did not work. Tell the user you could not do it."
+    elapsed_ms = (time.monotonic() - started_t) * 1000
+    journal.append(
+        kind=JournalRecordKind.EVENT,
+        name="tool.call.result",
+        session_id=SESSION_ID,
+        data={
+            "stage": "tool",
+            "name": call["name"],
+            "tool_call_id": call["id"],
+            "elapsed_ms": elapsed_ms,
+            "t_ms": started_t * 1000 + elapsed_ms,
+            "result": result,
+            "error": error,
+        },
+    )
+    print(f"  tool: {call['name']}({call['arguments']}) took {elapsed_ms:.0f} ms")
+    return result
+
+
+async def run_tools(
+    calls: list[dict],
+    speech_queue: asyncio.Queue[Speech | None],
+    journal: InMemoryRingBuffer,
+    llm_pass: int,
+    already_talking: bool,
+) -> list[dict]:
+    """Run one round of tools side by side. If they are slow, say so once."""
+    async with asyncio.TaskGroup() as tasks:
+        running = [tasks.create_task(call_tool(call, journal)) for call in calls]
+        _, unfinished = await asyncio.wait(running, timeout=FILLER_AFTER_S)
+        if unfinished and not already_talking:
+            waiting_for = next(
+                call["id"] for call, task in zip(calls, running, strict=True) if task in unfinished
+            )
+            await speech_queue.put(Speech(FILLER, llm_pass, "filler", waiting_for))
+    return [
+        {"role": "tool", "tool_call_id": call["id"], "content": task.result()}
+        for call, task in zip(calls, running, strict=True)
+    ]
+
+
+async def run_agent_streaming(
+    client: AsyncOpenAI,
+    user_text: str,
+    speech_queue: asyncio.Queue[Speech | None],
+    journal: InMemoryRingBuffer,
+) -> int:
+    """Ask the model, run any tools it wants, ask again. Return the number of passes."""
+    messages: list[dict] = [
+        {"role": "system", "content": "You are a helpful voice assistant. Keep it brief."},
+        {"role": "user", "content": user_text},
+    ]
+    llm_pass = 0
+    calls: list[dict] | None = None
+    while calls is None or calls:
+        llm_pass += 1
+        start_t = time.monotonic()
+        said, calls = await stream_one_pass(client, messages, speech_queue, llm_pass)
+        end_t = time.monotonic()
+        journal.append(
+            kind=JournalRecordKind.EVENT,
+            name="stage.agent.execute",
+            session_id=SESSION_ID,
+            data={
+                "stage": "agent",
+                "llm_pass": llm_pass,
+                "start_ms": start_t * 1000,
+                "end_ms": end_t * 1000,
+                "elapsed_ms": (end_t - start_t) * 1000,
+                "tools_requested": [call["name"] for call in calls],
+            },
+        )
+        if calls:
+            messages.append(
+                {
+                    "role": "assistant",
+                    "content": said or None,
+                    "tool_calls": [
+                        {
+                            "id": call["id"],
+                            "type": "function",
+                            "function": {"name": call["name"], "arguments": call["arguments"]},
+                        }
+                        for call in calls
+                    ],
+                }
+            )
+            messages += await run_tools(
+                calls, speech_queue, journal, llm_pass, already_talking=bool(said.strip())
+            )
+    await speech_queue.put(None)  # tells the drain there is nothing more to say
+    return llm_pass
+
+
+async def drain_speech_to_speaker(
+    tts, transport, speech_queue: asyncio.Queue[Speech | None], journal: InMemoryRingBuffer
+) -> tuple[dict[int | str, float], int, int]:
+    """Chapter 6's drain. It also notes when each pass, or a filler, was first heard."""
+    first_audio: dict[int | str, float] = {}
     accepted_chunks = rejected_chunks = 0
     while True:
-        sentence = await sentence_queue.get()
-        if sentence is None:
+        speech = await speech_queue.get()
+        if speech is None:
             break

+        source = "filler" if speech.kind == "filler" else speech.llm_pass
         synth_start = time.monotonic()
+        audio_start: float | None = None
+        audio_ms = 0.0
         sentence_accepted = sentence_rejected = 0
-        async for event in tts.synthesize(TTSInput(text=sentence)):
+        async for event in tts.synthesize(TTSInput(text=speech.text)):
             if event.type == TTSEventType.AUDIO and event.audio is not None:
                 accepted = await transport.send_audio(event.audio)
                 if accepted:
                     accepted_chunks += 1
                     sentence_accepted += 1
-                    if first_audio_t is None:
-                        first_audio_t = time.monotonic()
+                    audio_ms += event.audio.duration_ms
+                    audio_start = audio_start or time.monotonic()
+                    if not first_audio:
                         journal.append(
                             kind=JournalRecordKind.EVENT,
                             name="tts.first_audio",
                             session_id=SESSION_ID,
-                            data={"stage": "tts", "t_ms": first_audio_t * 1000},
+                            data={
+                                "stage": "tts",
+                                "kind": speech.kind,
+                                "tool_call_id": speech.tool_call_id,
+                                "t_ms": audio_start * 1000,
+                            },
                         )
+                    first_audio.setdefault(source, audio_start)
                 else:
                     rejected_chunks += 1
                     sentence_rejected += 1
@@ -195,21 +361,25 @@
             session_id=SESSION_ID,
             data={
                 "stage": "tts",
+                "kind": speech.kind,
+                "llm_pass": speech.llm_pass,
+                "tool_call_id": speech.tool_call_id,
                 "start_ms": synth_start * 1000,
-                "end_ms": time.monotonic() * 1000,
+                "first_audio_ms": None if audio_start is None else audio_start * 1000,
+                "audio_ms": audio_ms,
                 "elapsed_ms": (time.monotonic() - synth_start) * 1000,
                 "accepted_chunks": sentence_accepted,
                 "rejected_chunks": sentence_rejected,
-                "text": sentence,
+                "text": speech.text,
             },
         )
-    return first_audio_t, accepted_chunks, rejected_chunks
+    return first_audio, accepted_chunks, rejected_chunks


 async def run_turn(
     transport, stt, client, tts, journal, estimated_speech_end_t: float | None = None
 ) -> None:
-    """Finish the transcript, then write and speak the reply at the same time."""
+    """Finish the transcript, then run the agent and the voice at the same time."""
     # A turn can yield several FINAL segments; join them (as chapter 4
     # does) and stamp the gap start at the last one.
     finals: list[str] = []
@@ -231,17 +401,18 @@
         data={"stage": "stt", "text": final_text, "t_ms": stt_final_t * 1000},
     )
     print(f"  user: {final_text!r}")
-    sentence_queue: asyncio.Queue[str | None] = asyncio.Queue()
-    # Two tasks, one queue between them. If the model fails half-way, the
-    # TaskGroup also stops the drain, which would otherwise wait forever.
+    speech_queue: asyncio.Queue[Speech | None] = asyncio.Queue()
     async with asyncio.TaskGroup() as tasks:
-        tasks.create_task(stream_sentences_to_tts(client, final_text, sentence_queue, journal))
-        drain = tasks.create_task(
-            drain_sentences_to_speaker(tts, transport, sentence_queue, journal)
-        )
-    first_audio_t, accepted_chunks, rejected_chunks = drain.result()
+        agent = tasks.create_task(run_agent_streaming(client, final_text, speech_queue, journal))
+        drain = tasks.create_task(drain_speech_to_speaker(tts, transport, speech_queue, journal))
+    first_audio, accepted_chunks, rejected_chunks = drain.result()
     reply_enqueue_gap = (time.monotonic() - stt_final_t) * 1000
+    first_audio_t = min(first_audio.values(), default=None)
     total_gap = None if first_audio_t is None else (first_audio_t - stt_final_t) * 1000
+    # The answer is whatever the last model call said. A filler or a "let me look" from
+    # an earlier call breaks the silence, but it does not tell the user anything.
+    answer_t = first_audio.get(agent.result())
+    answer_gap = None if answer_t is None else (answer_t - stt_final_t) * 1000
     speech_end_to_stt_final = (
         None if estimated_speech_end_t is None else (stt_final_t - estimated_speech_end_t) * 1000
     )
@@ -257,6 +428,7 @@
         data={
             "stage": "turn",
             "total_gap_ms": total_gap,
+            "answer_gap_ms": answer_gap,
             "estimated_speech_end_to_first_audio_ms": v2v_gap,
             "estimated_speech_end_to_stt_final_ms": speech_end_to_stt_final,
             "reply_enqueue_gap_ms": reply_enqueue_gap,
@@ -276,6 +448,8 @@
             print("  (turn gap unavailable — TTS produced no audio)")
     else:
         print(f"  (turn gap: {total_gap:.0f} ms — STT final → first audio accepted)")
+        if answer_gap is not None and answer_gap > total_gap:
+            print(f"  (answer gap: {answer_gap:.0f} ms — STT final → first audio of the answer)")
         if v2v_gap is not None:
             print(f"  (voice-to-voice gap: {v2v_gap:.0f} ms — your last sound → first audio)")

@@ -351,7 +525,7 @@
             tts = create_tts("openai")
             resources.push_async_callback(close_if_supported, tts)

-            print("Ask for something that takes a few sentences. Ctrl-C to stop.\n")
+            print('Ask "What is the weather in Tokyo?" or "Set a five minute timer."\n')
             try:
                 await collect_turns(transport, detector, stt_factory, client, tts, journal)
             except (KeyboardInterrupt, asyncio.CancelledError):
```

</details>
<!-- END auto:diff -->
