# Architecture

This page is for people who change EasyCat. It shows how the parts fit together, who owns what, and which decisions stand.
The [developer textbook](development/) explains the same ground slowly, with the reasons and the traps.

## One turn

```text
microphone, browser or phone
  → transport → echo cancellation → noise reduction → voice activity detection (VAD)
  → speech-to-text (STT) → [is the turn over?] → agent → text-to-speech (TTS) → transport
  → speaker
```

- Echo cancellation comes before noise reduction. Noise reduction bends the sound in ways that the canceller cannot follow.
- The canceller listens to what the transport accepted for playing. What the TTS produced may never have been heard.
- Text goes from the agent to the TTS sentence by sentence, so the bot starts to speak before the answer is complete.
- The turn has five states: idle, the user speaks, the user pauses, the answer is on its way, the bot speaks. When the user
  speaks in one of the last two, that is a *barge-in*, and the bot stops.

## From a description to a conversation

```text
VoiceApp ──run, serve──▶ _launch ──▶ one session per caller
    └──────session─────────────────▶ resolve() ──▶ build() ──▶ Session
```

1. **`VoiceApp`** (`app.py`) says what the bot is made of. It is frozen, and decides nothing.
2. **`_launch/`** is behind `run()`, `serve()` and `check()`. It turns a word such as `"browser"` into settings, owns signals
   and the banner, and asks for a session for each caller.
3. **`resolve()`** (`session/_resolve.py`) makes every choice that the description leaves open: which provider with which
   key, who ends the turns, whether to cancel echo. It builds nothing and opens nothing, so a server, a test and
   `app.check()` can all ask it. A value that is wrong everywhere raises. What this machine lacks becomes a `Problem`.
4. **`build()`** (`session/_build.py`) constructs what was chosen, and closes it again if a later step fails.
5. **`Session`** (`session/_session.py`) runs one conversation.

A new rule about which part to use belongs into `resolve()`, with a row in `tests/session/test_resolve.py`.

## The packages

Read the table from the top. A package imports only from the rows below its own, and `just lint` checks that.

| Package | What is in it |
|---|---|
| `cli/` | the `easycat` command, and the templates of `easycat init` |
| `testing/` | [test helpers for users](testing-and-evals.md), stand-ins for providers, and contract tests for new ones |
| `server/` | the browser, WebSocket and WebTransport servers, and what all servers share: login, capacity, health, metrics, `SessionManager` |
| `session/` | one conversation. Start with its docstring, then `_turn_runner.py`, which drives a turn. |
| `debugger/` | the web page that shows recordings |
| `bundles/` | reading a recording back: summary, problems, latency, export |
| `agents/` | one bridge per agent framework |
| `stt/`, `tts/`, `vad/`, `smart_turn/` | one file per provider |
| `transports/` | one class for each way in and out |
| `text/` | sentences, Markdown, and what the TTS should not read out |
| `journal/` | writing a recording |
| `audio/` | formats, conversion, echo cancellation, noise reduction, key tones |
| `_internal/` | plumbing: owned tasks, locks, provider tables, environment variables |

`telephony/` stands apart. Its servers are above `server/`, and its helpers for the wire are below `transports/`. The files
next to the packages are `events.py`, `providers.py` (what each kind of provider must do), `errors.py`, `redaction.py`,
`cancel.py`, and `recipes.py` (agents ready to use).

## Who owns what

Most trouble comes from two places that both think they own a thing.

| Part | Owns | Does not own |
|---|---|---|
| `VoiceApp` | what a bot is made of, and the words for where it runs | the state of a call, and choices that depend on the machine |
| `_launch` | signals, the banner, one session per caller | what a setting means, and how a server shuts down |
| A server and its settings | address, token, limits, startup and shutdown | the bot that answers |
| `Session` | one conversation, its providers and its tasks | other conversations, logins, limits |
| Turn manager | whose turn it is | tasks and providers |
| Turn runner | the work of one turn | when a turn starts |
| Provider | its connection and its protocol | turns, and what the application does |
| Journal and bundles | the record of what happened | settings, and the behavior of the app |
| Agent framework | tools, memory, handoffs, prompts | sound |

## Agents

`Session` knows one interface, `AgentBridge` in `agents/base.py`. `agents/factory.py` recognizes the objects of the supported
frameworks and picks the bridge, and everything with an `async run(text)` method goes through `AgentRunner`.

- A bridge yields deltas, which are appended, or whole parts, which may replace earlier ones. If a replacement changes words
  that are already being spoken, the rest of that turn is silent and the transcript keeps the corrected text.
- An MCP client must be closed by the task that opened it, and every turn runs in a task of its own. So
  `agents/_openai_agents_mcp.py` gives each server a task that opens it, waits, and closes it.

[Agent bridges](extending/agent-bridge.md) explains the interface.

## When a part is missing

- **VAD** tries Silero, FunASR, then TEN, and says what to install if there is none. If the STT provider ends the turns
  itself, a VAD only helps the user interrupt, so the session warns and goes on without.
- **Noise reduction** uses RNNoise if it is installed, and otherwise passes the sound through.
- **Echo cancellation** is on for `"local"` and `"browser"` if the `aec` package is installed. Phones and other clients cancel
  echo themselves.

Name a backend in the settings, and a missing one is an error.

## Firm architecture decisions

These are settled. If you want to change one, change this list in the same pull request, together with its tests, and say
why. The tests are below `tests/`.

### Sessions

| Decision | Guarded by |
|---|---|
| `stop()` is the only way to end a session, and it may be called twice. It first lets the bot finish, or cancels everything with `force=True`. Then both release everything. | `session/test_session_lifecycle_teardown.py`, `session/test_session_stop_ordering.py` |
| After `stop()`, the journal can still be read and exported. | `session/test_session_lifecycle_teardown.py` |
| Every task has an owner that waits for it. Nothing is left behind to make a timeout look good. | `internal/test_task_scope.py`, `internal/test_teardown_budgets.py` |
| What users may import is a short list. Adding to it is a decision. | `test_public_api.py` |

### Interruptions

| Decision | Guarded by |
|---|---|
| A barge-in silences the bot at once. It does not wait for the agent or for a tool. | `session/test_session_streaming_barge_in.py` |
| Silence, stopping the model and stopping a tool are three things. A tool may finish its work, unheard. | `agents/test_langchain_langgraph_tool_drain.py`, `agents/test_openai_agents_bridge_cancellation.py` |
| The agent remembers only what the caller has heard. The transport says what was played. If it cannot, EasyCat makes a careful estimate. | `session/test_playout_tail.py`, `session/test_interruption_property.py` |
| Two sessions never share a memory. Each has a bridge of its own, even if they share the agent. | `agents/test_factory_reusable_spec.py` |

### Recordings

| Decision | Guarded by |
|---|---|
| `"off"` records nothing. `"light"` records turns, words and errors in memory, and counts what it had to drop. `"full"` records everything on disk. | `journal/`, `session/test_debug_config.py` |
| A recording never holds a key or a password. It does hold what people said, unless `redaction="pii"`. | `journal/test_sanitize.py`, `core/test_redaction_property.py` |
| Sound is recorded only if `capture_audio` allows it, at every level of detail. | `session/test_audio_capture_consent.py` |
| A copy of a running session is complete, or says what is missing. | `bundles/test_replay_and_bundle.py` |

### Providers

| Decision | Guarded by |
|---|---|
| A provider implements a protocol from `providers.py`. It inherits from nothing. | `contracts/`, `testing/test_contract_kit.py` |
| Each STT and TTS provider has one `ProviderSpec`: its classes, key, extra and addresses. Construction, `doctor`, `init` and redaction all read it. | `contracts/test_provider_catalog_metadata.py` |
| A provider's failure becomes an EasyCat error, and reaches the application without holding up the provider. | `providers/test_provider_errors.py` |
| Peers stay: all transports, all bridges, and both generations of PydanticAI and LangChain ([why](../plan/roadmap/2026-08-03-peer-set-adr.md)). | `contracts/test_provider_surface_matrix.py` |
| Two versions of an SDK that behave differently get two extras. `quickstart` has the smallest set that works. | `test_dependency_policy.py`, `test_extras_matrix.py` |

### Sound

| Decision | Guarded by |
|---|---|
| Each `AudioChunk` says its format. There is no sample rate for the whole program. | `audio/test_audio_format.py` |
| Conversion happens once, at a border, and gives the same sound however the chunks are cut. | `audio/test_audio_convert_property.py` |
| Durations are counted in samples. The clock of the event loop does not decide when somebody paused. | `session/test_turn_manager.py`, `vad/` |
| A slow event handler does not hold up the sound. | `session/test_audio_router.py` |

### Servers

| Decision | Guarded by |
|---|---|
| Check the token and the limits first. Only then create a session or open a provider. | `server/test_auth.py`, `telephony/` |
| Shutdown has a hard end, and also undoes sessions that are still starting. | `server/test_shutdown_draining.py`, `server/test_websocket_runtime_drain.py` |
| Queues have a limit, in items or in bytes. | `audio/test_bounded_queue.py`, `contracts/test_transport_contracts.py` |
| Examples and templates use these servers, and have none of their own. | `examples/`, `cli/` |

### Documentation

A test checks what can break for a reader: links, names, commands and code. No test checks wording. A list that comes from
the code has one generator and one test that compares the two.

## What EasyCat will not do

No tool API, memory, planner, prompt compiler or agent framework of its own: use the one you like. No hosted service for
recordings.

No voice-to-voice models such as OpenAI Realtime conversations or Gemini Live. EasyCat can say what happened in each step
because there are steps, and with one model from sound to sound there are none. Use the SDK of the provider for those.
