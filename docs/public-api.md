# Public API Contract

This page lists what `from easycat import ...` offers, and where everything else
is. `tests/test_public_api.py` pins the same list, so change both together.

## Rules

- `VoiceApp` is the way in. It describes a bot once and runs it anywhere:
  `VoiceApp(agent).run("local")`, `"text"`, `"browser"`, `"websocket"`,
  `"webtransport"`, `"twilio"` or `"telnyx"`.
- The top level has the app, the session, and the settings that a `VoiceApp` takes.
  Everything else is imported from the module that owns it. The
  [table below](#where-everything-else-is) says which one.
- Top-level names load when they are first used. A new one must not make
  `import easycat` import a provider SDK, a transport SDK or the telephony runtime.
- Snippets in the README, the docs, the examples and the scaffold templates may use
  only names from the list when they write `from easycat import ...`. CI checks it.
- The `Top-Level Allowlist` bullets must match `easycat.__all__` exactly. After a
  change, run `uv run pytest tests/test_public_api.py`.

## Preferred Imports

```python
from easycat import VoiceApp


VoiceApp(agent).run("local")
```

Choose providers and behaviour on the same object. A name is enough for most
providers, and a config object has the rest:

```python
from easycat import TurnTakingConfig, VoiceApp
from easycat.tts import ElevenLabsTTSConfig


app = VoiceApp(
    agent,
    stt="deepgram/nova-3",
    tts=ElevenLabsTTSConfig(voice="your-voice"),
    turn_taking=TurnTakingConfig(end_of_turn_silence_ms=700),
)
```

In a program that has an event loop already, use `await app.serve("local")`
instead of `app.run("local")`. To control one conversation yourself, make its
session:

```python
from easycat import VoiceApp
from easycat.events import STTFinal


async def main(agent) -> None:
    session = VoiceApp(agent).session("local")
    session.on(STTFinal, lambda event: print("You said:", event.text))
    await session.run()
```

`session.on` returns an `EventSubscription`. Its `unsubscribe()` method stops
listening, and calling it twice does no harm.

A server of your own can keep its sessions in a `SessionManager` and see every
teardown that failed, instead of guessing from the logs:

```python
report = await manager.stop_all(force=True)
for failure in report.failures:
    logger.error("session %r did not stop: %s", failure.key, failure.exception)
```

`report.ok`, `attempted_keys`, `stopped_keys`, `failed_keys` and `failures`
describe the sweep. A failed session stays registered, so you can try again.
`SessionStopReport` and `SessionStopFailure` are in
`easycat.server.session_manager` for annotations.

## Where Everything Else Is

| Module | What it has |
| --- | --- |
| `easycat.events` | Every event a session emits, such as `STTFinal`, `AgentFinal` and `TurnStarted`, and `EventBus`. |
| `easycat.errors` | `EasyConfigError` and the error codes that `easycat explain` describes. |
| `easycat.stt`, `easycat.tts`, `easycat.vad` | Provider configs, `create_*`, `available_*_providers` and `register_*_provider`. |
| `easycat.agents` | The bridge for each agent framework. |
| `easycat.server` | The settings of the servers, such as `BrowserServerConfig` and `TwilioServerConfig`, and what a server of your own needs. |
| `easycat.transports` | The connections, such as `WebSocketTransport`, `TwilioConnectionTransport` and `LocalTransportConfig`. |
| `easycat.telephony` | Outbound calls, DTMF, voicemail, IVR and the carrier helpers. |
| `easycat.audio` | `PCM16_MONO_16K` and the other formats, noise reduction and echo cancellation. |
| `easycat.text` | Output processors: `MarkdownStripProcessor`, `PauseProcessor`, `PhoneticReplacementProcessor`. |
| `easycat.providers` | The protocols that a provider of your own implements. |
| `easycat.cancel` | `CancelToken`. |
| `easycat.journal`, `easycat.bundles` | The record of a session, and `export_debug_bundle`. |
| `easycat.recipes` | `speak` and `transcribe_file`, for one call without a session. |
| `easycat.testing` | Scripted providers, turn assertions and contract suites. |

`EasyConfigError` is a `ValueError` and an `EasyCatError`. Catch `EasyCatError` for
everything that EasyCat itself reports.

## Who Is Calling

`WebSocketConnectionTransport.request`, `TwilioConnectionTransport.request`,
and `TelnyxConnectionTransport.request` expose the accepted `websockets`
handshake request when the server provides one. `WebRTCTransport.offer_request`
exposes the accepted aiohttp offer request when the transport is created by
the mounted WebRTC route, so session factories can derive per-connection
configuration from headers or URL query parameters.

`AuthResult` intentionally carries only an authorization verdict, not an
application principal. Applications that need a typed tenant or caller identity
should use the same verifier in the server auth policy and in the session
factory, reading the accepted request from the transport. See
[Binding a typed principal](deployment/production-servers.md#binding-a-typed-principal)
for the complete composition.

## Transport Extension Surface

Out-of-tree transports build on a small public surface re-exported from
`easycat.transports` (not from the top level, so `import easycat` stays
cheap). This surface is pinned by `tests/test_public_api.py` alongside the
top-level allowlist:

- `AudioQueueMixin` — inbound audio queue, `receive_audio()` iterator, and
  `TransportDegraded` emission plumbing for any custom transport.
- `ServerTransportBase` — `AudioQueueMixin` plus a managed `websockets`
  server lifecycle for server-style transports.
- `TransportDegraded` — the event those base classes emit on the session
  bus when frames are dropped or a peer tears down abnormally.

```python
from easycat.transports import AudioQueueMixin, ServerTransportBase, TransportDegraded
```

See the [extending guides](extending/) for complete custom provider and
transport walkthroughs, and `examples/custom_transport.py` for a runnable
custom transport.

## Provider Testing Extension Surface

`easycat.testing` is versioned as an extension surface but is not re-exported at
the top level, keeping `import easycat` lightweight. Out-of-tree provider and
bridge packages can subclass its offline contract suites:

- `STTProviderContractSuite`
- `TTSProviderContractSuite`
- `VADProviderContractSuite`
- `TransportContractSuite`
- `AgentBridgeContractSuite`
- `ContractSuite`
- `ProviderContractSuite`
- `RecordingAgentRecorder`
- `AGENT_BRIDGE_EVENT_KINDS`
- `contains_unredacted_sensitive_text`

```python
from easycat.testing import STTProviderContractSuite


class TestAcmeSTT(STTProviderContractSuite):
    provider_factory = AcmeSTT
```

The [extending guides](extending/) show the corresponding suite for each
provider surface and how to add optional live checks.

The scripted providers play one whole voice turn with no microphone, API key,
or network. They do not need pytest:

- `scripted_session` — a voice session of your agent or `VoiceApp` whose caller says one
  sentence.
- `scripted_turn_config` — an `EasyConfig` with every scripted part in place.
- `scripted_turn_providers` — the same parts as a `ScriptedTurnProviders` value.
- `ScriptedTransport`, `ScriptedVAD`, `ScriptedSTT`, `ScriptedAgent`,
  `ScriptedTTS` — the parts themselves.
- `silent_pcm16_chunk` — one chunk of silence.

The turn helpers test an agent, or check a recorded bundle. The
[testing guide](testing-and-evals.md) shows how to use them:

- `run_text_turn`, `run_text_turns`, `run_scripted_audio_turn` — run turns and
  return a `TurnResult`.
- `load_bundle` — open a recorded bundle. A `TurnResult` and a bundle are both a
  `RecordSource`, so every check below accepts either.
- `assert_exact_match`, `assert_regex`, `assert_no_error`,
  `assert_tool_called`, `assert_turn_completed`, `assert_latency` — the checks.
- `assert_llm_judge` — a check that asks a model, with `JUDGE_RUBRIC`.
- `extract_transcript`, `find_record`, `iter_records`, `turn_records` — read the
  records yourself.

## Agent Bridge Extension Surface

Agent framework bridges are public from `easycat.agents`, not from
the top-level `easycat` package. Application compilers and bridge authors can
depend on this surface:

- `AgentBridge` — async protocol implemented by every bridge.
- `AgentTurnInput` — normalized user turn input passed into bridges.
- `AgentBridgeEvent` — normalized stream event yielded by bridges, including
  append-only text deltas and indexed text-part replacements.
- `AgentRecorder` — write-side journal protocol passed into bridge turns.
- `FrameworkStateSnapshot` — JSON-safe framework state captured by bridges.
- `journal_interruption` — writes the journal records around the history change
  that a bridge makes in `apply_interruption`.
- `INTERRUPTION_NOTE` — standard history note used when a partial assistant
  response is interrupted.
- `BridgeTemplate` — starter base class for custom bridge authors; constructor
  `BridgeTemplate(*, display_name=None)`.
- `register_agent_detector` / `clear_agent_detectors` / `auto_adapt_agent` —
  registry hooks for adapting framework-native agent objects.
- `is_reusable_agent_spec` — reports whether an agent specification can be
  shared safely across sessions.
- `AgentRunner` / `AgentRunnerConfig` — wrapper for plain async `run(text)`
  agents; constructor `AgentRunner(agent, config=None)`.
- `OpenAIAgentsBridge` — constructor `OpenAIAgentsBridge(agent, *,
  run_config=None, context=None, use_previous_response_id=True, max_turns=None,
  hooks=None, mcp_servers=None)`.
- `PydanticAIBridge` — constructor `PydanticAIBridge(*, agent=None, deps=None,
  model_settings=None, graph=None, state_factory=None, initial_node_factory=None,
  agents=None, mcp_servers=None, toolsets=None)`.
- `RemoteResponsesAPIBridge` — constructor
  `RemoteResponsesAPIBridge(base_url, model, *, api_key=None, timeout=120.0,
  metadata=None, reasoning_effort=None)`.
- `GenericWorkflowBridge` — constructor
  `GenericWorkflowBridge(workflow, *, display_name=None)`.
- `LangChainBridge` — constructor `LangChainBridge(runnable, *,
  display_name=None, input_key="input", history_key="history",
  messages_input=False, include_types=..., session_id=None, config=None)`.
- `LangGraphBridge` — constructor `LangGraphBridge(graph, *, thread_id=None,
  messages_key="messages", display_name=None, include_types=...)`.
- `LlamaAgentsBridge` — constructor `LlamaAgentsBridge(workflow=None, *,
  client=None, base_url=None, workflow_name=None, input_key="message",
  context_key="context", turn_id_key="turn_id",
  interruption_note_key="easycat_interruption_note", preserve_context=True,
  run_kwargs=None, start_event_factory=None, event_text_extractor=None,
  human_response_event_factory=None, human_response_key="response",
  human_response_step=None, display_name=None, include_internal_events=False)`.

```python
from easycat.agents import PydanticAIBridge
```

## Top-Level Allowlist

### The app and its conversations

- `VoiceApp`
- `Session`
- `SessionManager`
- `SessionActions`

### Settings of an app

- `TurnTakingConfig`
- `TurnMode`
- `VADConfig`
- `SmartTurnConfig`
- `TimeoutConfig`
- `TelephonyConfig`
- `DebugConfig`

### Audio, recordings and errors

- `AudioChunk`
- `AudioFormat`
- `RunBundle`
- `EasyCatError`

### Around an app

- `require_env`

`easycat.__version__` is the installed version. As package metadata it is not in
`__all__`.

## Deprecation & Removal Policy

Stable symbols normally carry a machine-visible deprecation signal before
removal. During the pre-release period, obsolete APIs may be removed directly
when retaining them would preserve ownership ambiguity.

Starting with version 1.0.0, EasyCat follows Semantic Versioning: incompatible
changes to this documented public API require a major release,
backward-compatible additions require a minor release, and
backward-compatible fixes require a patch release.
