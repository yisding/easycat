# Agents and bridges

The agent reads what the caller said and writes the answer. `VoiceApp(agent)` accepts:

| What you have | What you do |
|---|---|
| An agent of a [framework that EasyCat knows](#the-bridges-that-easycat-has) | Pass it. |
| Code of your own | [Give it one method](#an-agent-of-your-own). |
| A framework that EasyCat does not know | [Write a bridge](#write-a-bridge). |

## The bridges that EasyCat has

A bridge turns one framework's way of running an agent into what EasyCat needs. `VoiceApp(agent)` makes the right one. Make
it yourself to set an option, for example `VoiceApp(LangGraphBridge(graph, thread_id="order-7"))`. A bridge remembers its
conversation, so on a server pass a function that makes one: `VoiceApp(lambda: LangGraphBridge(graph))`.

All of them are in `easycat.agents`. `LangChainBridge`, `LangGraphBridge`, `LlamaAgentsBridge` and
`GenericWorkflowBridge` also take a `display_name` for recordings.

**`OpenAIAgentsBridge(agent)`** for the OpenAI Agents SDK

| Option | Default | What it is |
|---|---|---|
| `context` | the session actions | what a tool finds in `ctx.context` |
| `run_config`, `hooks`, `max_turns` | `None` | passed on to the SDK's `Runner` |
| `use_previous_response_id` | `True` | let OpenAI keep the history, instead of sending it every time |
| `mcp_servers` | `None` | addresses or server objects, for this agent only |

**`PydanticAIBridge(agent=...)`** or **`PydanticAIBridge(graph=...)`**

| Option | Default | What it is |
|---|---|---|
| `deps` | the session actions | what a tool finds in `ctx.deps` |
| `model_settings` | `None` | passed on to the agent |
| `mcp_servers` or `toolsets` | `None` | more tools for this agent. Pass one of the two. |
| `state_factory`, `initial_node_factory` | required with `graph=` | make the state of the graph, and its first node from the caller's text |
| `agents` | `None` | the agents inside the graph, so that their words are spoken as they come |

**`LangChainBridge(runnable)`**

| Option | Default | What it is |
|---|---|---|
| `input_key`, `history_key` | `"input"`, `"history"` | where the text and the history go. `input_key=None` passes the bare text, and `history_key=None` no history. |
| `messages_input` | `False` | pass a list of messages instead. EasyCat does that by itself for a bare chat model. |
| `session_id`, `config` | of the session, `None` | for a `RunnableWithMessageHistory`, and for your own `RunnableConfig` |
| `include_types` | everything | which events to read. A filter also hides text that you send with `dispatch_custom_event`. |

**`LangGraphBridge(graph)`**, for a graph that was compiled with a checkpointer

| Option | Default | What it is |
|---|---|---|
| `thread_id` | a new one | an earlier conversation to go on with |
| `messages_key` | `"messages"` | where the text goes. `None` passes the bare text. |
| `include_types` | everything | as for LangChain |

**`LlamaAgentsBridge(workflow)`** for a LlamaIndex workflow, or **`LlamaAgentsBridge(base_url=..., workflow_name=...)`** for
one on a server (`client=` takes a `WorkflowClient` instead)

| Option | Default | What it is |
|---|---|---|
| `input_key`, `context_key`, `turn_id_key` | `"message"`, `"context"`, `"turn_id"` | the fields of the start event that hold the text, the conversation and the turn |
| `interruption_note_key` | `"easycat_interruption_note"` | the field that says that the last answer was interrupted. `None` leaves it out. |
| `preserve_context` | `True` | keep the `Context` of a local workflow [from turn to turn](#what-a-llamaagents-workflow-keeps-after-an-interruption) |
| `run_kwargs` | `None` | more arguments for `workflow.run()` |
| `start_event_factory`, `event_text_extractor` | `None` | functions that make the start event, and find the text in an event of your own |
| `human_response_key`, `human_response_step`, `human_response_event_factory` | `"response"`, `None`, `None` | how the caller's next words answer a workflow that asked a question |
| `include_internal_events` | `False` | also read the events of LlamaIndex itself |

**`RemoteResponsesAPIBridge(base_url, model)`** for a server that speaks OpenAI's Responses format

| Option | Default | What it is |
|---|---|---|
| `api_key` | `EASYCAT_REMOTE_AGENT_API_KEY` | the token of that server |
| `timeout` | 120 | seconds for one request |
| `metadata`, `reasoning_effort` | `None` | sent with every request. `reasoning_effort="none"` answers fastest. |

## An agent of your own

An object with `async def run(self, text)` that returns the answer is enough:

```python
from easycat import VoiceApp


class EchoAgent:
    async def run(self, text: str) -> str:
        return f"You said: {text}"


app = VoiceApp(EchoAgent)
```

EasyCat wraps it in an `AgentRunner`. The caller hears nothing until the whole answer is there. With
`VoiceApp(EchoAgent, agent_runner=AgentRunnerConfig(preemptive_generation=True))` the agent starts before the turn has
surely ended, and is cancelled if the caller goes on.

An object with `on_user_turn` can do more. It may yield the answer piece by piece, and it learns what the caller heard:

```python
from easycat import VoiceApp


class SupportWorkflow:
    def __init__(self) -> None:
        self.heard: list[str] = []

    async def on_user_turn(self, text: str):
        self.heard.append("")
        for word in ("We ", "are ", "open ", "until ", "nine."):
            self.heard[-1] += word
            yield word

    def apply_interruption(self, delivered_text: str) -> None:
        self.heard[-1] = delivered_text


app = VoiceApp(SupportWorkflow)
```

[Chapter 5 of the tutorial](../using-easycat/05-agent-bridges/README.md) builds one of these step by step. The
bridge behind it is `GenericWorkflowBridge`.

## Write a bridge

Subclass `BridgeTemplate` and write three methods:

```python
from easycat import VoiceApp
from easycat.agents import (
    AgentBridgeEvent,
    BridgeTemplate,
    FrameworkStateSnapshot,
    register_agent_detector,
)


class ParrotAgent:
    """Stands for an agent of your framework."""

    def __init__(self) -> None:
        self.history: list[str] = []

    async def stream(self, text: str):
        self.history.append("")
        for word in text.split():
            self.history[-1] += word + " "
            yield word + " "


class ParrotBridge(BridgeTemplate):
    def __init__(self, agent: ParrotAgent) -> None:
        super().__init__(display_name="Parrot")
        self._agent = agent

    async def stream_events(self, turn_input, recorder, cancel_token):
        async for text in self._agent.stream(turn_input.text):
            yield AgentBridgeEvent(kind="text_delta", text=text)

    def truncate_reply(self, delivered_text: str) -> None:
        self._agent.history[-1:] = [delivered_text]

    def snapshot_state(self) -> FrameworkStateSnapshot:
        return FrameworkStateSnapshot(fields={"history": self._agent.history}, kind="parrot")

    def reset(self) -> None:
        super().reset()
        self._agent.history.clear()


register_agent_detector(lambda agent: isinstance(agent, ParrotAgent), ParrotBridge)

app = VoiceApp(ParrotAgent)
```

The last lines make `VoiceApp` recognize an agent of your framework. `clear_agent_detectors()` undoes that in tests.

`stream_events` yields these. `BridgeTemplate` adds the last one, `done`:

| `kind` | Meaning |
|---|---|
| `text_delta` | more text for the answer. Yield it as it comes, and do not collect sentences. |
| `text_replace` | the whole text of the part `part_index`, which may replace an earlier one. Then every text event of the turn needs a `part_index`. |
| `tool_started`, `tool_delta`, `tool_result` | the life of a tool call, with `call_id` and `tool_name` |

If a replaced text was already on its way to the voice, EasyCat stops speaking for that turn, because the caller cannot
unhear it.

When the caller interrupts, EasyCat cancels the task that runs `stream_events`, and sets `cancel_token` for code that
does not `await`. Then it calls `truncate_reply` with the part of the answer that the caller heard. If your framework
keeps a history, also override `append_note(note)`, which adds a remark to it, and `replace_last_assistant_text(text)`,
which stores the answer as it was spoken, without Markdown.

[`workflow.py`](../../src/easycat/agents/workflow.py) is a bridge of EasyCat that is made this way.

### Without the template

`AgentBridge` in `easycat.agents.base` is the full protocol: `invoke`, `snapshot_state`, `apply_interruption`,
`replace_last_assistant_text` and `reset`. A session calls `invoke` with an `AgentTurnInput` and an `AgentRecorder`, the
object that writes to the journal. Change the history through `journal_interruption(...)`, so that the recording shows it.
`INTERRUPTION_NOTE` is the remark that EasyCat's bridges use.

`auto_adapt_agent(agent)` returns the bridge that a session would use, and `is_reusable_agent_spec(agent)` tells whether
several callers can share an agent.

### Test the bridge

```python
from easycat.testing import AgentBridgeContractSuite


class TestParrotBridge(AgentBridgeContractSuite):
    provider_factory = staticmethod(lambda: ParrotBridge(ParrotAgent()))
```

## What a LlamaAgents workflow keeps after an interruption

`LlamaAgentsBridge` hands the `Context` of a local workflow to the next turn, so what a step puts into `ctx.store` is
still there. That also holds after an interruption, if the interrupted run has ended. If a step ignores the
cancellation and goes on, its `Context` is still in use. The bridge then drops it, the next turn starts with an empty
store, and the recording has a `framework_error` called `LlamaWorkflowContextDropped`. Keep what you cannot lose in
storage of your own.
