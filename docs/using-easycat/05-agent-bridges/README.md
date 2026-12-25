# Chapter 5: Bring Your Agent

> Connect the agent you already have, find out whether it is fast enough to talk, and
> decide what it should remember after an interruption.

An agent that works well in a chat window can be painful on the phone, although nothing
in it is wrong. A voice asks three things of an agent that a chat window does not:

1. **Start quickly.** The caller hears nothing until the first words exist. How long the
   whole answer takes hardly matters.
2. **Stop when told.** Callers interrupt. Work for an answer nobody wants has to end.
3. **Remember what was heard, not what was written.** After an interruption those two
   differ.

This chapter goes through the three in that order, with the matching EasyCat class for
each agent framework in between.

## Prerequisites

- Python 3.11+, a microphone, and headphones.
- `uv sync --extra quickstart --group dev` from the repository root. Each framework
  below has its own extra. Install only the one you use.
- `OPENAI_API_KEY` for `run`, where it pays for speech only; the workflow uses no model.
  If it lives in `.env`, add `--env-file .env` after `uv run` in the commands below.
- Live runs send audio and transcripts to OpenAI and may cost money.

The `latency` and `matrix` commands need no key and no microphone.

## Start quickly: stream

Language models write one word after another. Your code can pass the words on as they
come, or collect them and return the finished answer. In a text program both look alike.
Here is what a caller gets:

```bash
uv run python docs/using-easycat/05-agent-bridges/main.py latency
```

```text
Milliseconds after EasyCat calls the agent. Same answer, same speed of writing.

on_user_turn         first audio   answer complete
returns a string            2130              2130
yields words                 610              2120
```

Both agents use the same stand-in for a model. It thinks for 400 ms and then writes one
word every 50 ms. The answer is complete at the same moment in both rows. The caller of
the second one has been listening for a second and a half by then.

The difference in code is small:

```python
async def on_user_turn(self, text):  # returns a string
    return "".join([word async for word in model(text)])


async def on_user_turn(self, text):  # yields words
    async for word in model(text):
        yield word
```

EasyCat collects the words it is given and sends TTS the first piece it can. That piece
ends at a comma or a full stop, but only if it has at least 12 characters, because a lone
"Yes," sounds clipped. If no such place comes, it ends after about 48 characters. After that
EasyCat sends whole sentences. A short opening like "Yes, we are open today." therefore helps twice. It is a
natural thing to say, and it can be spoken almost at once.

The bridges for agent frameworks stream by themselves. This matters for code you write.
[Streaming](../../teaching/06-streaming-agent/) in the scratch ladder builds the
mechanism.

## Pass your agent

A *bridge* translates between an agent framework and EasyCat: words and tool calls in
one direction, cancellation and corrections in the other. You rarely create one. Pass
your agent and EasyCat picks:

```python
VoiceApp(my_agent)
```

| You pass | EasyCat uses | Extra to install |
|---|---|---|
| OpenAI Agents SDK `Agent` | `OpenAIAgentsBridge` | `quickstart` or `openai-agents` |
| PydanticAI `Agent` | `PydanticAIBridge` | `pydantic-ai`, or `pydantic-ai-v2` |
| LangChain `Runnable` | `LangChainBridge` | `langchain`, or `langchain-v0` for 0.3 |
| Compiled LangGraph graph | `LangGraphBridge` | `langgraph` |
| LlamaIndex Workflow (LlamaAgents) | `LlamaAgentsBridge` | `llama-agents` |
| `RemoteResponsesAPIBridge(base_url=..., model=...)`, for an agent server that speaks OpenAI's Responses format (the Remote Responses API), your own or a hosted one | the bridge that you made | none |
| Your object with `on_user_turn(text)` | `GenericWorkflowBridge` | none |
| Your object with `async run(text)` | `AgentRunner` | none |

LangChain and LangGraph also need the package for your model. Where the table offers two
versions of an extra, choose the one your application already uses; they cannot be
installed together.

Auto-detection is the default path. You can see its answer for this chapter's own
objects:

```bash
uv run python docs/using-easycat/05-agent-bridges/main.py matrix
```

```text
Detected SupportWorkflow -> GenericWorkflowBridge (deep_mode=False)
Detected PlainAgent -> unchanged; Session adds AgentRunner
```

Some objects need a little help, and EasyCat stops with an error at startup and not in
the middle of a call:

- A LangGraph graph must be compiled with a checkpointer, because that is where the
  conversation is kept.
- A raw Pydantic graph has to be wrapped in `PydanticAIBridge(graph=..., ...)` by you.
  EasyCat cannot guess how to create its state.
- Realtime speech-to-speech agents are refused. EasyCat works with text between STT and
  TTS.

Frameworks differ in how they name things, and the bridge takes care of that. This LlamaIndex
workflow needs no model, so it is a good first test. Install the framework with
`uv sync --inexact --extra llama-agents`:

```python
from workflows import Workflow, step
from workflows.events import StartEvent, StopEvent

from easycat import VoiceApp


class ReceptionFlow(Workflow):
    @step
    async def answer(self, event: StartEvent) -> StopEvent:
        return StopEvent(result=f"You said: {event.message}")


VoiceApp(ReceptionFlow()).run("text")
```

The bridge starts the workflow with the caller's words in `event.message`, and speaks the
`result` of the `StopEvent`.

An `async run(text)` object is the smallest agent there is. It gets the caller's words,
returns a string, and can therefore never stream. Use it for experiments, and
`on_user_turn` for anything a caller will hear.

## Hear one: a workflow without a model

```bash
uv run python docs/using-easycat/05-agent-bridges/main.py run
```

Ask when support is open, and then "Which turn is this?" `SupportWorkflow` in `main.py`
is 15 lines of ordinary Python that match a few words and count turns. EasyCat treats it
like any other agent: the same STT, voice, turn-taking, and events. It returns whole
strings, which is fine here, because a fixed sentence takes no time to write.

## Stop when told

When the caller interrupts, EasyCat cancels the task your agent runs in. Any code that
is waiting at an `await` stops there. For most agents you have nothing to do.

There is one way to break this. A call that blocks, such as `time.sleep(2)` or
`requests.get(...)`, does more harm in a voice agent than in a chat agent. Audio in,
audio out, and your agent share one event loop, so while your code blocks, the
microphone is not read and the bot's voice runs dry. Use async clients, or move the work
to a thread with `asyncio.to_thread(...)`.

## Remember what was heard

[Chapter 3](../03-conversation-controls/) showed that after an interruption EasyCat
shortens the agent's memory to what the caller heard. The bridges for the frameworks above
know where that memory is kept, so there you have nothing to do.

For your own workflow, EasyCat cannot know where you keep history. The voice still stops,
but the agent goes on remembering the whole answer, and may later say "as I mentioned" about
something nobody heard. So write `apply_interruption`, which EasyCat calls with the text the
caller heard:

```python
async def on_user_turn(self, text):
    self.history.append({"role": "user", "content": text})
    answer = {"role": "assistant", "content": ""}
    self.history.append(answer)  # before the first word: an interruption can come any time
    async for word in model(self.history[:-1]):
        answer["content"] += word
        yield word


def apply_interruption(self, delivered_text):
    self.history[-1]["content"] = delivered_text
```

[Bring your own agent](../../teaching/14-bring-your-own-agent/) in the scratch ladder explains
the parts and lets you compare an agent with and without it.

## Custom workflows have shallow and deep modes

`on_user_turn(self, text)` is *shallow*. EasyCat sees words come out and nothing of what
happens inside. Most workflows need no more.

If you add a parameter named `recorder`, the workflow becomes *deep*:

```python
async def on_user_turn(self, text, *, recorder, cancel_token=None): ...
```

With `recorder` you can write your own steps and tool calls into the journal, so
[chapter 7](../07-observability/)'s tools show them. `cancel_token` tells code that has
no `await`, for example a loop in a thread, that the caller has interrupted.
`recorder.context.mcp_servers` holds the `mcp_servers` addresses from your `VoiceApp`,
which a custom workflow has to connect to by itself. Deep mode does not repair your
history; that is still `apply_interruption`.

## Give the tools the session actions

With `session_actions=SessionActions`, the tools of [chapter 4](../04-tools-actions/) can end the
call. Where they find the queue depends on the framework:

| Agent | In a tool |
|---|---|
| OpenAI Agents SDK | `ctx.context.end_call()` |
| PydanticAI | `ctx.deps.end_call()` |
| LangChain, LangGraph, or your own object | nothing is handed over, so make the queue and the agent together |

The last row, for one conversation:

```python
actions = SessionActions()
app = VoiceApp(build_agent(actions), session_actions=actions)
```

On a server each caller needs a queue of their own, so do the same in `per_session`:

```python
def for_this_caller(app, transport):
    actions = SessionActions()
    return app.replace(agent=build_agent(actions), session_actions=actions)


app.run("browser", per_session=for_this_caller)
```

## Construct a bridge when you need bridge options

You make a bridge yourself when the framework needs something that EasyCat cannot guess, such as
typed dependencies for PydanticAI, a thread configuration for LangGraph, or a server address for
LlamaAgents. The [bridge guide](../../extending/agent-bridge.md#the-bridges-that-easycat-has) lists
the options of each one.

One warning for LlamaIndex: a workflow that keeps running after it was cancelled loses
its `Context` store. The same page explains
[what a LlamaAgents workflow keeps after an interruption](../../extending/agent-bridge.md#what-a-llamaagents-workflow-keeps-after-an-interruption).

A bridge remembers its conversation, and so does your own workflow object. A browser or
phone server has many conversations at once, so give it something that makes a fresh one
for each caller: the class, `VoiceApp(SupportWorkflow)`, or a function
([chapter 1](../01-runtime-modes/)). A plain framework agent, such as `Agent(...)`, is
only a description and can be shared.

If you want to connect a whole framework and not one workflow, subclass public
`BridgeTemplate`. [Writing a custom agent bridge](../../extending/agent-bridge.md) is
the guide.

One more option for speed works only for `async run(text)` agents:

```python
from easycat.agents import AgentRunnerConfig

VoiceApp(my_agent, agent_runner=AgentRunnerConfig(preemptive_generation=True))
```

The agent then starts as soon as a transcript exists, before EasyCat is sure that you have
finished. If you go on speaking, that work is thrown away and done again. It buys time with
tokens, so use it only for agents without side effects. A bridge cannot do this, because it
cannot take back what it has already added to its history. An agent that streams from
`on_user_turn` usually gains more.

Continue with [the exercises](./EXERCISES.md).

## What you should be able to answer now

> Your agent takes four seconds to write an answer. Is that too slow for a call?

It depends on the first few words. If the agent streams and they are ready after half a
second, the caller waits half a second for the agent.

> An agent calls `requests.get(...)`, which takes two seconds. The bot was still
> speaking. What does the caller hear?

The voice breaks off when the audio already sent has been played, and an interruption
during that time goes unnoticed until the call returns.

> A caller interrupts your own workflow. The bot stops, but later refers to something the
> caller did not hear. What is missing?

`apply_interruption` on the workflow.

> Why must a server create a new `SupportWorkflow()` for every caller?

It counts turns and may keep history. Shared, one caller's conversation would leak into
another's.

## What's next

[Chapter 6](../06-session-control/) opens the `Session` behind `VoiceApp`: starting,
stopping, listening to events, and typing a turn instead of speaking it.
