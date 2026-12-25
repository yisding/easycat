# EasyCat Architecture

This page explains how EasyCat fits together: the audio pipeline, the
`session/` orchestrator package, the packages around it, the agent
bridges, and the fallback chains. It is the maintained home for architecture
prose; [CLAUDE.md](../CLAUDE.md) keeps only a short orientation map that links
here. Pair this explanation with the reference pages for
[events](reference/events.md), [EasyConfig fields](reference/easyconfig.md),
and the [session lifecycle](reference/session-lifecycle.md).

## Pipeline Flow

Transport (audio in) → EchoCanceller → NoiseReducer → VAD → STT →
[SmartTurn] → Agent → TTS → Transport (audio out).

AEC runs on the raw mic signal *before* NoiseReducer because NR's nonlinear
processing breaks AEC convergence.

The `EchoCanceller` also consumes bot playback accepted by the transport as
reference audio (fed in by `session/_echo_reference.py`) so it can subtract the
bot's own voice from the captured mic signal.

## Describing and Running a Bot

- `app.py` — `VoiceApp`, a frozen description of a bot, and what users call:
  `run()`, `serve()`, `session()`, `check()` and `replace()`. It holds names,
  configs, live parts or factories, and decides nothing.
- `_launch/` — what happens behind those calls. `places.py` turns a word such as
  `"browser"` into its settings object. `check.py` lists what is missing there,
  without opening anything. `sessions.py` makes one session, and calls the
  factories of the app for it. `runner.py` runs a conversation or a server until it
  is over or stopped, and owns signals and the banner. `terminal.py` prints and
  reads the terminal.
- `server/config.py`, `telephony/twilio_server.py` and `telephony/telnyx_server.py`
  — one settings object per kind of server. Each server module has one
  `serve(app, config, ...)` coroutine that opens a session per caller.

## The Session Package

`session/` contains the core orchestrator. Key files:

- `session/_resolve.py` — `resolve(description, where) -> Resolved` makes every
  choice a bot's description leaves open, with one short function per choice, and
  lists what would stop the bot on this machine. It has no side effects.
- `session/_build.py` — `build(resolved) -> Session` constructs what was chosen, in
  a fixed order, and closes what it has built when a later step fails.
- `session/_session.py` — `Session` class. Owns the public lifecycle API
  (start/stop/cancel_turn/reset_state/send_text/etc.) and turn-pointer state.
  `Session.__init__` is a short field-assignment shell that ends with a single
  `build_components(self, cfg)` call — a newcomer can scan the constructor in
  under a minute.
- `session/_components.py` — `build_components(session, cfg) -> SessionComponents`.
  Constructs the 7 stages, the shared `RunContext`, the `no-turn`
  `TurnContext`, the journal sink, the outbound audio queue, and every
  collaborator (AudioInput/AudioOutput/STTCommitter/TTSScheduler/TurnRunner/GreetingController),
  and makes their event-bus subscriptions and TurnManager bindings. Returns a frozen
  `SessionComponents` bundle the constructor unpacks onto private fields.
- `session/_wiring.py` — `SessionWiringContext`, a typed frozen dataclass of
  late-binding getters/setters (current_turn, is_running, enable_* flags,
  provider getters, emit, drain_session_actions,
  caller_id_system_message, stop, …) built once from the live Session and
  passed to every collaborator constructor. Also holds `_SessionTurnHandle`
  (the `TurnHandle` adapter). Imports `Session` only under `TYPE_CHECKING`.
- `session/_greeting.py` — `GreetingController`. Speaks the greeting once, via the
  bypass synth path: when the session starts, or on a phone on the first
  `CallAnswered` (a warm-transfer re-answer is ignored).
- `session/_caller_id.py` — `CallerIdState`. Holds the caller/callee identity
  + exposure policy and renders the caller-ID system message.
  `Session.call_identity` / `caller_id_exposure` delegate here;
  `private_identity` is the raw value that `session/_build.py` completes with what
  a phone transport reports.
- `session/_telephony_facade.py` — `TelephonyFacade` exposed as
  `session.telephony`. Wraps the helper list with `.get(type)`.
- `session/_streaming.py` — `consume_agent_stream()` reads the events of an agent
  and passes its text on to the TTS.
- `session/_sentence_buffer.py` — `SentenceBuffer` cuts that text into sentences
  while it arrives, and removes markdown.
- `session/_turn_runner.py` — Drives a single turn end-to-end (agent run →
  streaming → TTS scheduling).
- `session/_audio_input.py` — Takes captured audio through echo cancellation,
  noise reduction and the VAD to the STT provider.
- `session/_audio_output.py` — Sends queued audio to the transport and knows how
  much of it was heard. `session/_echo_reference.py` gives the echo canceller what
  the bot played.
- `session/_dtmf_burst.py` — sends in-band DTMF tone frames for
  `Session.play_dtmf_tones()` as one runtime-scope task that caller
  cancellation cannot truncate. It waits for queued TTS to drain, takes the
  outbound send lock, sends a playout fence mark and arms the transport's
  `ProtectedPlayback` guard before the first tone frame, then resolves the
  playback handle from the guard's completion mark. A mark-only transport
  resolves through an `easycat_dtmf_N` playback mark, and a bare
  transport resolves `"estimated"`. Tone frames feed the AEC reference
  (resampled to the near-end rate), emit `AudioOut` with `turn_id=None`, and
  never count toward a turn's audio bytes. Under `"pii"` journal redaction,
  their `AudioOut` and captured copies are silence of the same length.
- `session/media_output.py` — `SessionMediaOutput`, a weak-reference
  adapter exposing `play_dtmf_tones()` and `synthesize_bypass()` to helpers
  that must not keep a session alive. `wire_outbound_pipeline` binds a
  per-session `InBandDTMFDelivery` to it.
- `session/_tts_scheduler.py` — `TTSScheduler.prepare()` builds and
  normalizes TTS payload text before scheduling synthesis/playback.
- `session/_stt_committer.py` — Commits finalized STT transcripts into the
  turn lifecycle.
- `session/interruption.py` — Audio-byte estimation for barge-in: maps TTS
  output back to what the user heard.
- `text/sentences.py` — Cuts a streamed reply into whole sentences.
- `text/open_markdown.py` — Tells whether the streamed text stops inside a
  Markdown span, so it has to be held back.
- `session/_application_records.py` / `session/_dtmf_output.py` — validation
  for `Session.record()` entries, and conversion of rendered DTMF tones to the
  transport's output format.
- `session/debug.py` — `DebugConfig`, how much of a conversation is recorded and
  where. `session/_emergency_export.py` writes a debug bundle when the process exits
  abnormally.
- `session/_types.py` — `SessionParts` (the live objects and values a `Session`
  is assembled from), `TurnState`, `Agent` protocol.

## Core Modules Around the Session

- `config/easy.py` — `EasyConfig` and `TextSessionConfig` translate their fields into a
  `VoiceApp`. Field-by-field documentation lives in the
  [EasyConfig reference](reference/easyconfig.md).
- `telephony/config.py` — `TelephonyConfig`, the settings of phone calls.
- `events.py` — `EventBus` pub/sub with sync/async handlers. Two event
  layers: provider-scoped (`STTEvent`, `TTSEvent`) emitted by providers,
  mapped to EasyCat-level events (`STTFinal`, `TTSAudio`, `TurnStarted`,
  etc.) by Session. The full catalog lives in the
  [events reference](reference/events.md).
- `providers.py` — `@runtime_checkable` Protocol definitions for all provider
  interfaces (`STTProvider`, `TTSProvider`, `VADProvider`, `Transport`,
  `NoiseReducer`, `EchoCanceller`). Providers use duck typing, not
  inheritance. The second half of the file holds the optional capabilities,
  such as `playback_acknowledgements()` and `protected_playback()`. The
  `ProtectedPlayback` protocol lets a transport hold a barge-in `clear` until
  an in-band DTMF burst has played; see
  [Extending transports](extending/transport.md).
- `session/turn_manager.py` — 5-state FSM (IDLE → USER_SPEAKING → USER_PAUSED →
  PROCESSING → BOT_SPEAKING) with pre-roll buffering and interruption
  detection. Supports VAD (automatic) and PUSH_TO_TALK turn modes.
- `journal/` — the record of what a session did. `ExecutionJournal` records
  events, spans, and metrics. `JournalView` provides query access. The
  journal is the single source of truth for all observability.
  `journal/memory.py` holds the in-memory journal (`debug="light"`)
  and `journal/sqlite.py` the on-disk one (`debug="full"`).
- `redaction.py` — the rules that strip secrets and personal data from
  journals, bundles, and CLI output.
- `session/_stages/` — one small class per provider call. Each stage says how its
  provider is called and what to record; `ProviderStage` in
  `session/_stages/provider_stage.py` does the recording, failure, and latency work for
  all of them. `session/_stages/records.py` writes the journal records and
  `session/_stages/capture.py` stores the audio, with consent.
- `bundles/` — `RunBundle` for serializing/loading complete session
  recordings. `load_bundle()` for test fixtures. `bundles/serialize.py` is
  the canonical record/config → JSON-safe-dict walk shared by the bundle
  exporter and the debugger (one serializer, so live views and exported
  bundles cannot drift).
- `debugger/` — aiohttp debugger UI for live journals and exported bundles.
  `debugger/server.py` holds the entry points and assembles the app from
  `RouteGroup`s, one per concern: `debugger/_core_routes.py` (read-only
  inspection), `debugger/_audio_routes.py` (WAV and waveform),
  `debugger/_aec_routes.py`, `debugger/_bundle_routes.py` (replay, export,
  annotations), `debugger/_dev_routes.py` (the dev session selector), and
  `debugger/_live_feed.py` (the WebSocket). `debugger/_origin_guard.py`
  refuses cross-origin requests to all of them. Behind the routes,
  `debugger/_sources.py` adapts journals and bundles to `DebuggerSource`,
  `debugger/records.py` filters and searches records,
  `debugger/_aec_diagnostics.py` shapes the `debugger/_aec.py` signal math,
  and `debugger/_audio.py` coerces PCM.
- `cli/` — Typer command surface for `init`, `doctor`, `bundles`,
  `inspect`, and `replay`. The `bundles`/`journal` command
  implementations live one-per-file under `cli/debug/` (follow, grep,
  diff, export, promote, latency, replay), with `cli/debug/bundles.py`
  as the Typer app assembly.
  `cli/diagnose/` splits `doctor` into the command, environment checks, and
  host checks.
- `server/` — the browser, WebSocket, and WebTransport servers plus what every
  server shares: `server/capacity.py` holds `CapacityGate` (session cap and
  draining), `server/health.py` answers `/health/live`, `/health/ready`, and
  `/metrics` for these servers and the phone servers,
  and `server/websocket_runtime.py` holds `WebSocketSessionRuntime`.
  Application code imports these names from `easycat.server`.
  `_internal/auth.py` owns the unified `AuthPolicy` / `BearerTokenAuth` layer,
  and `transports/webrtc_signaling.py` holds `WebRTCSignalingHandlers`, the
  single copy of the stateless WebRTC config/stats/health/root/CORS
  handlers that both the singleton `transports/webrtc.py` transport and the
  multi-session `server/browser.py` delegate to.
- `_internal/` — plumbing that several packages use and no application should
  import: task ownership (`_internal/task_scope.py`), locks and counters
  (`_internal/concurrency.py`), logging, metrics, the provider tables, and
  small helpers such as loopback-host and auth-token normalization
  (`_internal/net.py`) and env-var flag parsing (`_internal/env.py`).
- `_provider_registry.py` — every provider family's table in one place, for the
  CLI and error messages. It imports all the provider packages, so it sits
  above them at the package root.
- `smart_turn/` — Optional ONNX-based endpoint detection that classifies
  whether a user has finished speaking, enabling faster turn transitions
  without waiting for silence timeout.
- `audio/dtmf_tones.py` — ITU-T Q.23 DTMF tone rendering
  (`DTMFToneConfig`, `render_dtmf_pcm16`, `render_dtmf_mulaw`) and the
  `DTMFTonePlayback` handle. A leaf with no numpy dependency that imports only
  the stdlib and `audio/g711.py`, so `session/` can render tones without
  importing `telephony/`. `easycat.telephony` re-exports its public names.
- `session/_turn_context.py` — `TurnContext` per-turn state (timing,
  playback tracking, cancel token; created fresh each turn) and the
  `TurnHandle` protocol. The stages receive one with every call.

## Provider Subpackages

`stt/`, `tts/`, `vad/`, `transports/`, `telephony/`: one provider per file,
each implementing the corresponding Protocol. Base classes (`STTBase`,
`TTSBase`, `ServerTransportBase`) provide shared plumbing; `AudioQueueMixin`,
`ServerTransportBase`, and `TransportDegraded` are re-exported from
`easycat.transports` for out-of-tree transports (see
[extending/](extending/README.md)).

Providers that differ only in wire format share a base. The Twilio and Telnyx
transports build on `transports/_telephony_protocol.py` and
`transports/_telephony_lifecycle.py`, and keep their message formats in
`transports/_twilio_messages.py` and `transports/_telnyx_messages.py`; both
carriers' voice servers run on `telephony/_voice_server.py`. Cartesia and ElevenLabs share the
persistent multi-context socket path in `tts/_multi_context_base.py`.
`transports/webtransport.py` owns the WebTransport listener and re-exports the
public names; HTTP/3 CONNECT handling, per-session streams, and the
per-connection transport live in `transports/_webtransport_h3.py`,
`transports/_webtransport_session.py`, and
`transports/_webtransport_connection.py`.

`stt/factory.py` and `tts/factory.py` each build a `ProviderCatalog`
(`_internal/provider_catalog.py`) from one `ProviderSpec` per backend. Construction,
doctor, scaffolding, and redaction all read that spec. To add a new STT/TTS
provider, write its module and add one spec. `create_stt(spec, **options)` and
`create_tts(spec, **options)` build a provider from a name, a config, or an
already built provider.

## Agent Bridges

`agents/` defines `AgentBridge` (the single contract
between Session and agents) with implementations `OpenAIAgentsBridge`,
`PydanticAIBridge`, `GenericWorkflowBridge`, `RemoteResponsesAPIBridge`,
`LlamaAgentsBridge`, `LangChainBridge`, and `LangGraphBridge`. `AgentRunner`
(in `agents/runner.py`) implements `AgentBridge`
by wrapping a simple `async run(text) -> str` object — used for basic agents
that need timeout/cancellation/history. `auto_adapt_agent()` in
`agents/factory.py` detects known framework objects and returns
the right bridge. `agents/_langchain_messages.py` holds the
message handling common to the LangChain and LangGraph bridges.

`agents/_openai_agents_mcp.py` turns the MCP server URIs in
`EasyConfig.mcp_servers` into OpenAI Agents SDK servers and owns their
connections. An MCP client has to be closed by the task that connected it, and
every turn runs in its own task, so each server has one background task that
connects it, waits, and closes it. The bridge connects during warmup or on the
first turn and closes in `aclose()`. Servers the user built belong to the user.
Sessions can share one SDK `Agent`, so the bridge runs a copy of it carrying
the extra servers and never changes the original.

Bridge text is either a flat sequence of unindexed `text_delta` events or an
indexed sequence whose `text_replace` snapshots replace complete response
parts and whose deltas append within those parts. Session repairs replacements
before TTS admission; a replacement that crosses admitted speech clears and
suppresses the rest of that turn's playback while preserving the corrected
final transcript.

## Dual-Backend Fallback

- VAD: `create_vad` auto-resolves Silero → FunASR → TEN and raises if
  none resolve. When the STT provider ends the turns (`native_endpointing`), the
  VAD only detects barge-in, so `create_session` logs a warning and runs without
  it instead of failing.
- Noise reduction: `create_noise_reducer` uses RNNoise when it is installed,
  else passthrough.
- Echo cancellation: `create_echo_canceller` builds from
  `EchoCancellationConfig` — LiveKitAEC when enabled and available, else
  `PassthroughAEC`; `EasyConfig` derives a transport-aware default via
  `enable_echo_cancellation`.

VAD and noise reduction can each be forced to a single backend via
`VADConfig.backend` / `NoiseReducerConfig.backend`.

## Key Patterns

- **Protocol over inheritance** — all providers defined as `typing.Protocol`
  in `providers.py`.
- **Async-first** — all I/O is async; providers are async iterators.
- **Cooperative cancellation** — `CancelToken` (not exceptions) for turn/TTS
  cancellation.
- **Describe, then build** — `VoiceApp(...)` describes, and `app.session(...)` builds
  a `Session`. `create_stt()`, `create_tts()`, `create_vad()` and
  `create_noise_reducer()` build one part.
- **Event bus injection** — a provider config that declares optional
  `event_bus` receives the session bus when unset; no provider requires it.
  Injected STT/TTS/VAD/noise/AEC/transport instances that emit
  provider-scoped events expose synchronous `set_event_bus(bus)`. Private
  attribute probes are compatibility-only.
- **Silent stand-ins** (`session/_silent.py`) — `NoopSTT`, `NoopTTS`,
  `NoopVAD`, `NoopTransport` fill the parts a session was built without, such
  as every audio stage of a text session.
- **Scripted providers** (`testing/scripted.py`) — `ScriptedSTT`,
  `ScriptedTTS`, `ScriptedVAD`, `ScriptedTransport` play one voice turn in
  tests and demos with no microphone, key, or network.

## Firm Architecture Decisions

**Status: accepted.** These decisions are the default for implementation,
review, and release work. They exist to prevent a new audit or isolated fix
from reopening a settled cross-cutting contract. A change that contradicts
one of them must update this section first, explain the migration and
compatibility impact, and update the named contract tests in the same pull
request. A passing implementation test alone is not enough to reverse a
decision.

### Public API and session lifecycle

- `await session.stop(force=False)` is the single public graceful teardown
  operation. It drains in-flight work before releasing every owned backend.
- `await session.stop(force=True)` is the single public forceful teardown
  operation. It cancels in-flight work first and then performs the same
  complete backend teardown. `async with session:` uses this mode on exit.
- `stop()` is idempotent. There are no separate public `close()` or
  `destroy()` phases and no aliases for them.
- A clean stop preserves a read-only postmortem view for
  `session.journal.read()` and `session.export_debug_bundle(...)`.
- The curated top-level exports and the documented bridge/provider protocols
  are the public API. New exports require an intentional public-API update;
  removals require a documented deprecation and migration period, including
  before 1.0.

This supersedes proposals to restore teardown aliases, expose backend-specific
close phases, or infer the public API from everything importable. Enforce it in
`tests/test_public_api.py` and the session lifecycle teardown tests.

### Interruption, cancellation, and agent history

- Barge-in stops audible output immediately: cancel TTS generation and clear
  buffered transport playback without waiting for agent or tool cleanup.
- Transport playback acknowledgements are authoritative for what the user
  heard. When a transport cannot acknowledge playback, EasyCat uses a
  conservative delivered-audio estimate rather than treating generated text
  as delivered text.
- Audio cutoff, model generation cancellation, and tool/action cancellation
  are separate policies. A non-interruptible tool may finish, but it never
  keeps audio playing.
- Assistant history commits only content known to have been delivered. The
  current user request survives interruption; undelivered assistant output
  does not.
- Every stateful bridge is session-owned unless its contract explicitly
  declares safe sharing. Each turn uses one authoritative history key.
  Framework checkpoints and conversational history are separate state and
  must not overwrite each other.
- Cancellation-resistant tasks remain owned until they finish or their
  resource boundary is forcibly terminated. A queue, send, journal append, or
  cleanup task cannot be detached merely to make a timeout appear bounded.

This supersedes generated-text history commits, bridge-global mutable history,
and coupling audible cutoff to tool completion. Enforce the shared semantics
through `tests/contracts/test_agent_bridge_contracts.py`, the bridge-specific
cancellation suites, and session cancellation/lifecycle tests.

### Journal completeness, privacy, and retention

The three debug modes have distinct, stable meanings:

| Mode | Journal contract |
| --- | --- |
| `off` | No session journal or captured artifacts. |
| `light` | Bounded in-memory turn, control, event, and error history; no per-frame audio artifacts. Any eviction is counted and surfaced. |
| `full` | Durable, replay-complete stage detail and configured artifacts. |

- Audio persistence is controlled by the separate capture-consent policy.
  Raising the debug mode never bypasses that policy.
- Raw journals are PII-bearing diagnostic data. The default write policy
  removes credentials and secrets while preserving replay-critical content.
  Irreversible PII redaction is an explicit policy choice.
- Redacted CLI views and coding-agent context exports apply their own
  share-safe projection regardless of the raw journal policy.
- Redaction, storage backend, durability, capacity, and retention are
  independent settings; changing one must not silently change another.
- Live export reads a stable journal and artifact snapshot or reports a
  sequence gap. It never presents a racing partial export as complete.

This supersedes treating light mode as per-frame capture, treating raw bundles
as share-safe, and coupling retention to redaction. Enforce the matrix in the
EasyConfig default tests, journal backend tests, bundle/export tests, and
redaction contract tests.

### Provider and extension boundaries

- `providers.py` owns structural protocols. Provider implementations use
  structural typing and do not need framework inheritance.
- Provider catalogs are the sole source of construction metadata:
  implementation/config classes, capabilities, credentials, install extras,
  probe modules, entry points, and sensitive API domains.
- Provider identity is role-qualified. STT, TTS, VAD, audio-processing, and
  transport registrations cannot silently overwrite one another because they
  reuse a display name or install extra.
- Factories, doctor, scaffolding, validation, and redaction derive their views
  from the catalogs. They do not maintain parallel provider lists.
- Runtime dependencies such as the event bus are injected centrally at the
  factory boundary.
- Provider failures map to the stable EasyCat error taxonomy and are published
  without awaiting application handlers while provider lifecycle locks are
  held.
- A public provider guarantee describes observable behavior. An accepted
  control request is not documented as a guaranteed transcript unless every
  shipped implementation and the installable contract kit prove it.

This supersedes name-only cross-catalog merges, hand-maintained capability
tables, and provider-specific exception surfaces. Enforce it through
`tests/contracts/`, `tests/testing/`, the provider session matrix, and public
API tests.

### Streaming audio format and clock semantics

- `AudioChunk.format` is authoritative at every boundary. EasyCat has no
  implicit process-wide sample rate.
- Resampling and other streaming conversion keep state across chunks. Splitting
  identical input at different chunk boundaries must not materially change the
  resulting audio, duration, or sample accounting.
- Conversion happens once at a named provider or transport boundary. Live
  paths use the selected quality backend when available and use the documented
  fallback only when it is not.
- The AEC far-end reference is the normalized audio accepted for outbound
  playback, not raw provider output or a pre-send approximation.
- VAD debounce, pre-roll, playback progress, and interruption estimates use
  audio position rather than event-loop scheduling time.
- Observability handlers never sit on the serialized audio delivery path in a
  way that can delay, abort, or mis-account an already accepted frame.

This supersedes stateless per-frame resampling, repeated implicit conversions,
and wall-clock VAD accounting. Enforce it with chunk-split equivalence,
duration-drift, AEC reference, VAD/pre-roll, and transport accounting tests.

### Toolchain, dependency majors, and extras

- CI uses an exact version in every `setup-uv` step; contributors may use any
  compatible `0.12.x` or `0.13.x` release accepted by `pyproject.toml`.
  `[tool.uv].required-version` accepts the compatible contributor range that
  can faithfully consume the committed lockfile. The `uv_build` requirement is
  an independent bounded build-backend range.
- A dependency extra never spans behaviorally incompatible SDK majors.
  PydanticAI and LangChain major lines are explicitly named and tested in
  isolated environments. PydanticAI v2 is the primary supported line, and its
  v1 compatibility extra has a documented retirement path; LangChain 0.3 and
  1.x remain separate supported lines.
- Extras describe dependencies, not whether a capability exists. Provider
  discovery comes from the catalog, so empty marker extras are not a capability
  registry.
- `quickstart` contains the smallest supported happy path. Heavy audio
  processing, AEC, alternative frameworks, and server stacks remain opt-in.
- The `all` extra is generated or mechanically validated from the supported
  dependency extras, with intentional license or major-version exclusions
  listed once.
- Minimum-version, current-version, and incompatible-major coverage run in
  distinct CI lanes; widening a range requires evidence from the corresponding
  lane.

This supersedes alternating between exact and ranged uv policy in the same
field, allowing one SDK extra to cross a major boundary, and using empty extras
as discovery metadata. Enforce it in `tests/test_dependency_policy.py`, extras
matrix tests, minimum-version CI, and release validation.

### Documentation and test selection

- Human explanations are authored prose. Schema-derived references and generated
  command blocks have exactly one generator and one checked-in output, and a
  test fails when the two differ.
- Documentation tests check what can break for a reader: links, anchors,
  generated references, and code that runs. They do not assert wording.
- Tests that execute product behavior stay in the fast loop.
- `just test-fast` is deterministic, credential-free, and time-bounded.
  Optional extras, supported minimums, and real installed SDK contracts run in
  dedicated CI or nightly jobs. Live provider tests stay explicitly marked
  and separate.
- In-process documentation/script tests restore every module and global they
  replace; otherwise they use subprocess isolation.

This supersedes exact-prose guards, multiple generated sources of truth, and
moving behavioral coverage out of the fast loop for convenience. Enforce it
with `just test` and `just docs`.

### Transport ingress and server ownership

- Public ingress authenticates and validates resource bounds before minting a
  stream token, constructing providers, or starting a session.
- The server modules and their shared capacity/auth helpers own multi-session
  admission, startup rollback, draining, and shutdown. Runnable examples and
  scaffolds delegate to those helpers instead of maintaining alternate
  production lifecycle implementations.
- In-progress startup is not published as a live session. Shutdown cancels and
  rolls it back; successfully started sessions are registered before normal
  handling continues.
- Inbound audio and outbound event queues are byte/count bounded. Forced
  shutdown and stalled-send bounds use hard deadlines that do not wait
  indefinitely for cancellation acknowledgement.
- Public configuration additions preserve existing positional field order or
  are keyword-only.

This supersedes authenticate-after-allocation flows, independently managed
example servers, unbounded transport queues, and soft timeouts presented as
hard deadlines. Enforce it with transport contracts, server lifecycle tests,
telephony authentication tests, and public configuration compatibility tests.

## Layer Ownership

The highest-risk architectural failure mode is overlapping abstractions that
each own a different version of session construction, server lifecycle, or
debugging. The **Must Not Own** column is the load-bearing half:

| Layer | Owns | Must Not Own |
|---|---|---|
| `Session` | One conversation/call/client pipeline and lifecycle. | Process routing, multi-client server policy, deployment auth. |
| `VoiceApp` | What a bot is made of, and the words for where it runs. | Live state of a call, or choices that depend on the machine. |
| `_launch` | Signals, the banner, and one session per caller. | Which part a setting stands for, and how a server drains. |
| `ServerConfig` | Address, token, and limits of one server. | The bot that answers. |
| Journals/bundles | Durable truth for runtime inspection and replay. | Application configuration. |
| Evals | CI-friendly assertions over conversations, journals, and runtime metrics. | Live transport implementation details. |

`Session` is the per-call pipeline object: STT, TTS, VAD, noise reduction, echo
cancellation, transport, agent bridge, event bus, turn state, the
start/stop/cancel/reset/send-text lifecycle, the journal sink, and telephony
helper attachment for a single session. Do not turn it into a server or a
registry — active session limits, readiness, auth, route mounting, and graceful
process shutdown belong above it.

`VoiceApp` is the complete declaration of a bot. Anything that makes sessions takes
one and calls `app.session(...)`, and a server lets the user change it for each caller
with `per_session`.

Deciding and constructing are two steps. `resolve()` in `session/_resolve.py` makes
every choice: which provider each role uses and with which key, who ends the turns,
whether echo is cancelled, which audio format the TTS sends. It builds no provider,
imports no optional package, opens no socket or device, and changes neither its input
nor the process, so a test, a preview, and a server can all ask it. It reads the
environment once, through one argument. A value that is wrong everywhere raises; what
this machine lacks, such as a key or an extra, becomes a `Problem` in the result.
`build()` in `session/_build.py` constructs what was chosen and decides nothing. A new
rule about which part to use belongs in the resolver, with a row in
`tests/session/test_resolve.py`.

Every catalog must answer "is this value already a live provider?" the same way, so
that rule lives in the stdlib-only leaf `easycat._internal.provider_instances`.

## Non-goals

Permanently out of bounds: voice-to-voice realtime APIs, an EasyCat-native tool
API, an EasyCat-native MCP client or tool registry, an EasyCat-native
planner/router, EasyCat-native memory or a prompt compiler, an EasyCat-native
multi-agent abstraction beyond compatibility bridges, and a hosted
observability backend.

### Chained only: why voice-to-voice is out of scope

Chained voice pipelines (STT → agent → TTS) and voice-to-voice realtime
sessions (bidirectional audio streamed through one model) look similar at
30,000 feet and are fundamentally different at every altitude that matters for
a runtime:

| Axis | Chained pipeline | Voice-to-voice realtime |
|---|---|---|
| Audio flow | Discrete turns: user audio → transcript → agent → audio | Continuous bidirectional stream, no turn boundary |
| Latency target | P50 <1.0s, P90 <1.6s (acceptable conversational) | P50 <300ms, P90 <500ms (human-native) |
| State shape | Text history + delivered-audio ledger | Live multimodal session state owned by the model |
| Transcripts | Always available (STT output) | Partial, delayed, or absent |
| Interruption | Cancel TTS queue + patch text history | Session-level cancel signal to live model |
| Tool calls | Between turns | Mid-audio-stream while audio flows both ways |
| Cost model | STT seconds + text tokens + TTS characters | Audio input/output tokens (10–30× per-word cost) |
| Provider landscape | Deepgram, Cartesia, ElevenLabs, OpenAI STT/TTS | OpenAI Realtime, Gemini Live |
| Failure modes | STT errors, VAD false positives, TTS drift | Model hallucinations, WebSocket drops, audio token overruns |
| Debugging primitives | Recorded STT input, recorded TTS output, turn-by-turn journal | Recorded bidirectional audio |

Serving both with one runtime would force every abstraction to satisfy both the
"discrete turn with clean STT/Agent/TTS boundaries" model and the "continuous
multimodal session" model, so every abstraction would compromise on both. The
`Stage` protocol would grow fused-stage escape hatches, the journal would need
partial deferred records, the interruption contract would need two code paths,
the debugger UI would need two views,
and users would need two mental models. The common-runtime savings are small;
the per-abstraction compromises compound everywhere.

The debug-first thesis is *only* credible if the runtime can answer "what
happened, and at which stage" uniformly. Chained pipelines support that
completely: transcripts, VAD and Smart Turn decisions, agent text, and TTS audio
are recorded, and every stage boundary is journaled. Voice-to-voice sessions do
not: transcripts are provider-decided, audio is bidirectional and huge, tool
calls happen mid-stream without commit boundaries, and "which stage was slow"
collapses into "the model was slow, we don't know why".

Users who want voice-to-voice should use the provider SDK directly (OpenAI
Realtime, Gemini Live). EasyCat's contribution is a debug-first runtime for the
chained pipeline, and that is what it optimizes for end to end.

## Related Pages

- [Developer textbook](development/) — the chapter-by-chapter newcomer path
  through architecture, source ownership, tests, pitfalls, and change recipes.
- [Events reference](reference/events.md) — every public event type and when
  it fires.
- [EasyConfig field reference](reference/easyconfig.md) — every construction field.
- [Session lifecycle](reference/session-lifecycle.md) — start, stop/force,
  and postmortem journal reads.
- [Public API contract](public-api.md) — the stable top-level import surface.
- [Maintainer guide](../CLAUDE.md) — commands and the short orientation map.
- [Observability](observability.md) — journals, bundles, the debugger UI,
  metrics, and traces.
