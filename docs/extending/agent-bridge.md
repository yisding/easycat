# Writing a Custom Agent Bridge

Agents plug into the Session through `ExternalAgentBridge`, the single
contract defined in `easycat.integrations.agents.base`. There are three
tiers, and most custom agents never need the full protocol:

1. **A plain async agent** — any object with `async def run(text) -> str`.
2. **A workflow object** — any object with `on_user_turn(...)`, wrapped by
   `GenericWorkflowBridge` automatically.
3. **A full bridge** — implement `ExternalAgentBridge` yourself (what the
   OpenAI Agents / PydanticAI / LangChain / LangGraph integrations do).

`auto_adapt_agent()` (re-exported from `easycat`) detects known framework
objects; `EasyConfig(agent=...)` calls it for you.

## Tier 1: a plain async agent

The smallest complete agent — Session wraps it in `AgentRunner`, which adds
timeout, cancellation, and conversation history:

```python
from easycat import EasyConfig, run


class EchoAgent:
    async def run(self, text: str) -> str:
        return f"You said: {text}"


run(EasyConfig.mic(agent=EchoAgent()))
```

## Tier 2: a workflow object

Objects with `on_user_turn` get wrapped in `GenericWorkflowBridge`. Shallow
mode returns a string (or an async iterator of string deltas for streaming):

```python
class SupportWorkflow:
    def __init__(self) -> None:
        self.history: list[str] = []

    async def on_user_turn(self, text: str) -> str:
        self.history.append(text)
        return f"Turn {len(self.history)}: {text}"
```

Deep mode adds `recorder` (and optionally `cancel_token`) parameters so your
orchestration can journal tool calls and support mid-turn barge-in:

```python
async def on_user_turn(self, text, *, recorder, cancel_token=None) -> str: ...
```

After an interruption EasyCat calls `apply_interruption(self, delivered_text)` on
the workflow, if it has that method, with the part of the reply that the user
heard. Cut the last reply in your own history down to it. If you use
`interruption_mode="message"`, also accept a `note=None` parameter: when `note` is
set, add it to the history and leave the reply as it is.

## Tier 3: the full bridge protocol

Write a bridge when you own a framework with internal execution state. Start
from `BridgeTemplate`, which implements the whole protocol and leaves you three
methods:

```python
from easycat.integrations.agents import (
    AgentBridgeEvent,
    BridgeTemplate,
    FrameworkStateSnapshot,
)


class MyFrameworkBridge(BridgeTemplate):
    def __init__(self, agent) -> None:
        super().__init__(display_name=type(agent).__name__)
        self._agent = agent

    async def stream_events(self, turn_input, recorder, cancel_token):
        async for chunk in self._agent.stream(turn_input.text):
            yield AgentBridgeEvent(kind="text_delta", text=chunk)

    def truncate_reply(self, delivered_text: str) -> None:
        self._agent.truncate(delivered_text)

    def snapshot_state(self) -> FrameworkStateSnapshot:
        return FrameworkStateSnapshot(
            fields={"history_len": len(self._agent.history)}, kind="my_framework"
        )
```

Override `append_note(note)` as well to support `interruption_mode="message"`.
[`generic_workflow.py`](../../src/easycat/integrations/agents/generic_workflow.py)
is a shipped bridge that is built this way.

The session talks to these members of `ExternalAgentBridge` (see
`easycat/integrations/agents/base.py` for the authoritative docstrings). You can
also implement them directly, without the template:

| Member | Purpose |
| --- | --- |
| `async invoke(turn_input, recorder, cancel_token)` | Run one turn, yielding `AgentBridgeEvent`s (`text_delta`, `text_replace`, `tool_started`, ...). |
| `snapshot_state()` | JSON-safe `FrameworkStateSnapshot` of framework state. |
| `apply_interruption(delivered_text, note=None, recorder=None)` | Without a `note`, cut the last reply down to what the user heard. With one, leave the reply and add the note to the history. |
| `replace_last_assistant_text(text)` | Adopt the post-processed (Markdown-stripped) reply. |
| `reset()` | Clear all framework state for a fresh session. |

Change the history through `journal_interruption(...)` from
`easycat.integrations.agents`, as `BridgeTemplate` does. It writes the journal
records around the change, and skips the change if the journal cannot record it.

## Verifying conformance

```python
from easycat.integrations.agents import AgentRunner
from easycat.integrations.agents.base import ExternalAgentBridge
from easycat.integrations.agents.generic_workflow import GenericWorkflowBridge


def test_workflow_adapts_to_bridge() -> None:
    bridge = GenericWorkflowBridge(SupportWorkflow())
    assert isinstance(bridge, ExternalAgentBridge)


def test_plain_agent_wraps_into_bridge() -> None:
    runner = AgentRunner(EchoAgent())
    assert isinstance(runner, ExternalAgentBridge)
```

The in-tree behavioral contract — the bridge *event grammar* every
implementation must produce — lives in
[`tests/contracts/test_agent_bridge_contracts.py`](../../tests/contracts/test_agent_bridge_contracts.py).

## Notes

- Append-only bridges yield unindexed `text_delta` events as text arrives;
  Session splits them into sentences for TTS. Buffering a whole reply before
  yielding adds first-audio latency.
- A bridge with indexed, replaceable framework parts yields
  `text_replace(text=..., part_index=N)` for the complete current part, then
  indexed `text_delta` events for continuations. Repeating `text_replace` at
  `N` replaces that part. Do not mix indexed and unindexed text events in one
  turn.
- Session repairs replacements while text is still buffered. If replacement
  changes text after TTS admission, playback is cancelled and cleared and the
  rest of that turn is not synthesized; the corrected final transcript still
  completes normally. This avoids replaying duplicate speech over a stale
  audible prefix.
- Honor `cancel_token` cooperatively — check it between model/tool steps
  rather than relying on task cancellation.
- `apply_interruption` receives the text the user actually heard
  (estimated from delivered audio), not the full generated reply.

## What a LlamaAgents workflow keeps after an interruption

`LlamaAgentsBridge` hands the `Context` of a local workflow from one turn to the
next, so what a step puts into `ctx.store` is there again in the next turn. That
also holds after an interruption, provided the cancelled run has ended. If a step
ignores the cancellation and the run is still going, its `Context` is still in use.
The bridge then drops it, the next turn starts with an empty store, and the journal
gets a `framework_error` record of type `LlamaWorkflowContextDropped`. Keep anything
you cannot afford to lose in storage of your own. After every interruption the
bridge also adds an `easycat_interruption_note` field to the next start event, which
tells the workflow that the user may not have heard all of its last answer.
`LlamaAgentsBridge(workflow, interruption_note_key=...)` renames the field, and
`None` turns it off.
