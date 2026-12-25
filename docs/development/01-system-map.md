# Chapter 1 — The System Map

EasyCat is a chained voice runtime. It accepts audio through a transport,
extracts a user turn, asks an agent or workflow for a response, synthesizes
that response, and sends audio back. Around that apparent line is the harder
work: formats, endpointing, cancellation, provider lifecycles, history,
forensic recording, security, and multi-session process ownership.

The first maintainer skill is knowing which layer owns a question.

## 1.1 The Public Product and the Runtime Beneath It

Application authors encounter a progression of surfaces:

```mermaid
flowchart TB
    APP["VoiceApp\nproduct + serving modes"]
    EASY["EasyConfig\nfriendly provider descriptors"]
    FACTORY["create_session()\nresolution + wiring"]
    SESSION["Session\none conversation"]
    COLLAB["session collaborators\nrouter / committer / runner / scheduler"]
    STAGES["stages\nrecordable boundaries"]
    PROVIDERS["providers\nSTT / TTS / VAD / transport / audio processing"]

    APP --> EASY --> FACTORY --> SESSION --> COLLAB --> STAGES --> PROVIDERS
```

The progression is a ladder, not a set of competing APIs:

- [`VoiceApp`](../../src/easycat/app.py) chooses a product mode
  (`local`, `text`, `browser`, `websocket`, `webtransport`, `twilio`, or `telnyx`) and owns the
  synchronous versus asynchronous serving entrance.
- [`EasyConfig`](../../src/easycat/config/easy.py) accepts provider names,
  typed provider configs, and a small number of prebuilt objects.
- [`create_session`](../../src/easycat/config/easy.py) hands that description to
  [`resolve`](../../src/easycat/session/_resolve.py), which makes every choice left
  open, and the result to [`build`](../../src/easycat/session/_build.py), which
  constructs the providers and the session.
- [`Session`](../../src/easycat/session/_session.py) owns exactly one
  conversation and delegates focused concerns to collaborators.
- [`stages`](../../src/easycat/session/_stages) wrap live boundaries with uniform
  recording, snapshots, and error metadata.
- [`providers.py`](../../src/easycat/providers.py) defines structural
  interfaces. Implementations live in the provider subpackages.

Do not bypass a rung merely because the lower layer is importable. A change to
`VoiceApp` is product-surface work; a change to `SessionParts` is private
runtime work. They have different compatibility obligations.

## 1.2 Feature Map

The table below is an ownership map, not a marketing list.

| Capability | Primary implementation | Neighboring contracts |
| --- | --- | --- |
| Product modes and dev mode | [`app.py`](../../src/easycat/app.py) | [`tests/test_app.py`](../../tests/test_app.py) |
| Friendly configuration and presets | [`config/easy.py`](../../src/easycat/config/easy.py) | [EasyConfig reference](../reference/easyconfig.md) |
| Choosing the parts of a session | [`session/_resolve.py`](../../src/easycat/session/_resolve.py) | [`tests/session/test_resolve.py`](../../tests/session/test_resolve.py) |
| Session construction | [`session/_build.py`](../../src/easycat/session/_build.py) | [`session/_types.py`](../../src/easycat/session/_types.py) |
| Audio in and out | [`session/_audio_input.py`](../../src/easycat/session/_audio_input.py), [`session/_audio_output.py`](../../src/easycat/session/_audio_output.py) | [`audio/format.py`](../../src/easycat/audio/format.py) |
| Turn detection and smart endpointing | [`session/turn_manager.py`](../../src/easycat/session/turn_manager.py), [`smart_turn/`](../../src/easycat/smart_turn/) | [`tests/session/test_turn_manager.py`](../../tests/session/test_turn_manager.py) |
| Agent and workflow support | [`agents/`](../../src/easycat/agents) | [`tests/agents/`](../../tests/agents) |
| Streaming speech output | [`session/_streaming.py`](../../src/easycat/session/_streaming.py), [`session/_sentence_buffer.py`](../../src/easycat/session/_sentence_buffer.py), [`session/_tts_scheduler.py`](../../src/easycat/session/_tts_scheduler.py) | [`tts/input.py`](../../src/easycat/tts/input.py) |
| Tools and session actions | [`session/actions.py`](../../src/easycat/session/actions.py) | [`events.py`](../../src/easycat/events.py) |
| Debug journals and replay | [`journal/`](../../src/easycat/journal), [`bundles/`](../../src/easycat/bundles) | [journal record reference](../reference/journal-records.md) |
| Browser debugger | [`debugger/`](../../src/easycat/debugger) | [observability guide](../observability.md) |
| Provider discovery | [`_internal/provider_catalog.py`](../../src/easycat/_internal/provider_catalog.py) | [`stt/factory.py`](../../src/easycat/stt/factory.py), [`tts/factory.py`](../../src/easycat/tts/factory.py) |
| WebSocket/WebRTC production process | [`server/`](../../src/easycat/server) | [`server/session_manager.py`](../../src/easycat/server/session_manager.py) |
| Twilio and call policy | [`telephony/`](../../src/easycat/telephony), [`transports/twilio.py`](../../src/easycat/transports/twilio.py), [`transports/_telephony_protocol.py`](../../src/easycat/transports/_telephony_protocol.py) | [telephony feature chapter](../using-easycat/10-telephony/) |

If a capability appears in several rows, ask which object owns its state. For
example, Twilio media bytes belong to a transport, one call's policy belongs
to a session and helpers, and admission/shutdown of many calls belongs to a
server.

## 1.3 Package Dependency Direction

Imports point down. A package may import from the rows below its own, and never
from a row above it:

```mermaid
flowchart TD
    CLI["cli · testing"]
    SERVER["server"]
    SESSION["session · debugger"]
    BUNDLES["bundles"]
    PARTS["agents · smart_turn · stt · text · transports · tts · vad"]
    JOURNAL["journal"]
    AUDIO["audio"]
    INTERNAL["_internal"]

    CLI --> SERVER --> SESSION --> BUNDLES --> PARTS --> JOURNAL --> AUDIO --> INTERNAL
```

`uv run lint-imports` checks this order. It also checks that `stt/`, `tts/` and
`vad/` do not import each other. The contracts are in
[`pyproject.toml`](../../pyproject.toml).

Two packages are in no row. `config/` names every other package, because
`EasyConfig` can describe any of them. `telephony/` is on both sides of
`transports/`: its voice servers use the transports, and the Twilio and Telnyx
transports use its call identity, stream tokens and DTMF parser.

A type that two rows share belongs in the lower one, or in a small module at the
package root. [`cancel.py`](../../src/easycat/cancel.py),
[`events.py`](../../src/easycat/events.py) and
[`providers.py`](../../src/easycat/providers.py) are such modules. When an import
would point up, move the shared thing down instead of importing it lazily.

Import weight is also architecture. [`easycat/__init__.py`](../../src/easycat/__init__.py)
loads each top-level name when it is first used (PEP 562), so `import easycat`
does not eagerly import optional SDKs, audio models, aiohttp, or telephony runtime
code. Optional dependencies should be checked at the feature boundary, not at
package import.

## 1.4 Four Kinds of State

EasyCat keeps state at four lifetimes:

| Lifetime | Examples | Owner |
| --- | --- | --- |
| Process | admission capacity, dev session registry, server metrics | the server module and its `CapacityGate`, debugger registry |
| Session | providers, agent bridge, journal, event bus, helpers | `Session` |
| Turn | cancellation token, transcript segments, playback accounting | `TurnContext` |
| Frame/event | `AudioChunk`, `STTEvent`, `TTSEvent`, public `Event` | immutable or short-lived values |

```mermaid
flowchart TB
    PROCESS["process"]
    S1["session A"]
    S2["session B"]
    T1["turn A.1"]
    T2["turn A.2"]
    F1["frames + events"]

    PROCESS --> S1
    PROCESS --> S2
    S1 --> T1
    S1 --> T2
    T1 --> F1
```

The strongest newcomer rule is: **never store shorter-lived mutable state on a
longer-lived shared object without an explicit key and cleanup policy.**
Conversation history on a process-global bridge, STT futures on `Session`
instead of `TurnContext`, or a single transport reused across clients all
violate that rule.

## 1.5 The Three Runtime Planes

The data, control, and evidence planes introduced in the book overview map to
specific code:

- Data: [`session/_audio_input.py`](../../src/easycat/session/_audio_input.py),
  [`session/_audio_output.py`](../../src/easycat/session/_audio_output.py),
  [`session/_streaming.py`](../../src/easycat/session/_streaming.py), and the
  provider protocols.
- Control: [`session/turn_manager.py`](../../src/easycat/session/turn_manager.py),
  [`session/_turn_runner.py`](../../src/easycat/session/_turn_runner.py), and
  [`_internal/task_scope.py`](../../src/easycat/_internal/task_scope.py).
- Evidence: [`events.py`](../../src/easycat/events.py),
  [`session/_journal_sink.py`](../../src/easycat/session/_journal_sink.py),
  stage wrappers, and [`_internal/telemetry.py`](../../src/easycat/_internal/telemetry.py).

An interruption is an especially important example. `Session` cancels the turn's
`CancelToken` and the provider work behind it, then emits one `Interruption`
event, which the journal sink records. The record is evidence that the cutoff
happened. Nothing is cancelled by writing or reading it.

## 1.6 Read the Code in This Order

1. [`app.py`](../../src/easycat/app.py) — see what a user can choose, and what
   they can do with the result.
2. [`_launch/runner.py`](../../src/easycat/_launch/runner.py) — see what
   `app.run(...)` does with it.
3. [`session/_resolve.py`](../../src/easycat/session/_resolve.py) — see every choice
   made, one function each.
4. [`session/_build.py`](../../src/easycat/session/_build.py) — see those choices
   become concrete collaborators.
5. [`session/_session.py`](../../src/easycat/session/_session.py) — scan fields
   and public verbs, not every helper.
6. [`session/_components.py`](../../src/easycat/session/_components.py) — see the
   collaborator graph in one place.
7. [`providers.py`](../../src/easycat/providers.py) and
   [`session/_stages/provider_stage.py`](../../src/easycat/session/_stages/provider_stage.py) —
   tell what a provider must do from what a stage records about it.

Then read [`tests/test_public_api.py`](../../tests/test_public_api.py) and
[`tests/docs/test_reference_sync.py`](../../tests/docs/test_reference_sync.py)
to see how the repository keeps the public exports and their reference pages
from silently drifting.

## 1.7 Common First Misreadings

- `Session` is not the multi-client server. It is one conversation.
- `EventBus` is not the durable observability backend.
- A stage is not a provider base class.
- `STTEvent` and `TTSEvent` are provider-scoped values; `STTFinal` and
  `TTSAudio` are EasyCat session events.
- A transport returning `True` means it accepted a chunk at its contract
  boundary. It does not universally prove that a human heard it.
- `EasyConfig` fields can be descriptors; `Session.from_providers(...)` takes
  live instances.
- Everything importable from a submodule is not automatically stable public
  API.

## Checkpoint

Before continuing, answer:

1. Which layer should construct a provider from the string
   `"deepgram/nova-2"`?
2. Which object owns a single turn's playback acknowledgements?
3. A provider in `stt/` needs a helper from `session/`. What do you change?
4. Where would you add a stable top-level import, and which test would change?
5. Which plane should record that an interrupt signal passed through the TTS
   stage, and which plane actually stops TTS?

Next: [Chapter 2 — Session Construction and Lifecycle](02-session-lifecycle.md).
