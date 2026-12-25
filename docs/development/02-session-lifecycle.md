# Chapter 2 — Session Construction and Lifecycle

A `Session` is the ownership boundary for one conversation. It is built
synchronously, started asynchronously, used on one event loop, and stopped
exactly through `stop(force=...)`. Nearly every resource leak or shutdown race
can be understood as a violation of that ownership story.

## 2.1 The Configuration Ladder

EasyCat has two intentionally different configuration levels:

```mermaid
flowchart LR
    USER["EasyConfig\nstrings + typed configs + policies"]
    RESOLVE["session/_resolve.py\nmake every choice, build nothing"]
    BUILD["session/_build.py\nconstruct, or roll back"]
    LOW["SessionParts\nlive instances"]
    SESSION["Session\nunstarted"]

    USER --> RESOLVE --> BUILD --> LOW --> SESSION
```

[`EasyConfig`](../../src/easycat/config/easy.py) is an application-facing
description. Its `stt` field may be `"deepgram/nova-2"`, a registered config
dataclass, or a live provider. Its defaults can depend on transport and
provider capabilities: it resolves shortcut strings before computing
smart-turn and audio-alignment defaults.

[`SessionParts`](../../src/easycat/session/_types.py) is the private runtime
input. Its provider fields contain constructed instances. Callers who own their
providers reach every one of its fields through
`Session.from_providers(...)`.

[`create_session`](../../src/easycat/config/easy.py) is the funnel between
the two, in two steps.

[`resolve`](../../src/easycat/session/_resolve.py) decides. It checks the settings
and makes every choice they leave open: the providers and their keys, who ends a
turn, echo cancellation for this transport. It constructs nothing and changes
nothing. A value that is wrong everywhere raises, and what this machine lacks comes
back as a list of problems, such as a missing key.

[`build`](../../src/easycat/session/_build.py) constructs. It:

1. allocates the stable session id;
2. constructs journal and artifact resources when debugging is enabled;
3. constructs the providers, transport, turn manager, agent bridge, and telephony
   helpers that were chosen;
4. builds a `SessionParts` and `Session`;
5. wires outbound call identity and optional debugger/emergency-export hooks;
6. rolls back owned resources if construction fails; and
7. returns an unstarted session.

That last point is important. Callers may subscribe events or attach other
pre-start behavior before any live audio resource opens.

## 2.2 Constructor Versus Components

The `Session` constructor establishes primitive ownership. `build_components`
constructs the dependency graph:

```mermaid
flowchart TD
    INIT["Session.__init__"]
    PRIM["providers, agent, EventBus,\nTurnManager, journal, RuntimeScope"]
    BUILD["build_components(session, cfg)"]
    CTX["RunContext + no-turn TurnContext"]
    STAGES["7 stages"]
    COLLAB["AudioInput, AudioOutput\nSTTCommitter\nTTSScheduler\nTurnRunner\nGreetingController"]
    SUBS["EventBus subscriptions\nTurnManager bindings"]
    BUNDLE["SessionComponents"]

    INIT --> PRIM --> BUILD
    BUILD --> CTX
    BUILD --> STAGES
    BUILD --> COLLAB
    BUILD --> SUBS
    CTX --> BUNDLE
    STAGES --> BUNDLE
    COLLAB --> BUNDLE
    SUBS --> BUNDLE
    BUNDLE --> INIT
```

Read [`session/_session.py`](../../src/easycat/session/_session.py) until the
single `build_components(self, cfg)` call, then move to
[`session/_components.py`](../../src/easycat/session/_components.py). It is
the authoritative construction-order map. It returns a frozen
`SessionComponents` bundle, which `Session._unpack()` assigns to its historical
private field names.

The main collaborators have narrow responsibilities:

| Collaborator | Owns | Does not own |
| --- | --- | --- |
| [`AudioInput`](../../src/easycat/session/_audio_input.py) | the receive loop: AEC, noise reduction, VAD and the STT feed | when a turn starts or ends (`TurnManager`) |
| [`AudioOutput`](../../src/easycat/session/_audio_output.py) | outbound queue drain, transport delivery accounting, waits for playback | turn policy or agent history |
| [`EchoReference`](../../src/easycat/session/_echo_reference.py) | what the bot played, for the echo canceller | the canceller itself (`AudioStage`) |
| [`DtmfBursts`](../../src/easycat/session/_dtmf_burst.py) | key tones that no other audio may split | how a tone sounds (`audio/dtmf_tones.py`) |
| [`STTCommitter`](../../src/easycat/session/_stt_committer.py) | STT event consumption, segment commits, stream teardown | stream start and pre-roll priming (TurnStart), or when a user turn semantically ends |
| [`TTSScheduler`](../../src/easycat/session/_tts_scheduler.py) | TTS payload preparation, synthesis scheduling, TTS cancellation | agent stream grammar |
| [`TurnStart`](../../src/easycat/session/_turn_start.py) | opening a turn of the caller and priming its STT stream | when a turn starts (`TurnManager`) |
| [`TurnRunner`](../../src/easycat/session/_turn_runner.py) | the final transcript, and that no two turns use the agent at once | raw transport receive loop |
| [`SpokenReply`](../../src/easycat/session/_spoken_reply.py) | the agent stream and its synthesis, and the interruption notice to the agent | how text is cut into sentences (`_streaming`) |
| [`ApplicationTurns`](../../src/easycat/session/_application_turns.py) | `send_text()` and `prompt_agent()` | turns of the caller |
| [`TurnCancellation`](../../src/easycat/session/_cancellation.py) | barge-in and every other way to silence the bot | whether a barge-in happened (`TurnManager`) |
| [`SessionLifecycle`](../../src/easycat/session/_lifecycle.py) | the order of start and stop | the state flags, which `Session` holds |
| [`GreetingController`](../../src/easycat/session/_greeting.py) | the one greeting, at the start or when a call is answered | general agent turns |
| [`SessionJournalSink`](../../src/easycat/session/_journal_sink.py) | event-to-record projection | application reaction to events |

If new behavior spans several collaborators, first ask whether it is a new
orchestration policy or several independent leaf changes. Do not put it back
into the constructor just because `Session` can reach every object.

## 2.3 Typed Late Binding

Collaborators need live session state: the current turn, the current agent
after a swap, enable flags, and lifecycle callbacks. Construction order makes
passing raw values unsafe, while giving every collaborator the whole `Session`
would create tight coupling.

[`session/_wiring.py`](../../src/easycat/session/_wiring.py) solves this with a
frozen `SessionWiringContext` of typed getters and callbacks:

```mermaid
flowchart LR
    SESSION["Session\nmutable live state"]
    WIRING["SessionWiringContext\nlate-binding callables"]
    ROUTER["AudioInput\nAudioOutput"]
    COMMIT["STTCommitter"]
    SCHED["TTSScheduler"]
    RUNNER["TurnRunner"]

    SESSION --> WIRING
    WIRING --> ROUTER
    WIRING --> COMMIT
    WIRING --> SCHED
    WIRING --> RUNNER
```

The getters close over `Session` and resolve values when invoked. A
collaborator built early can therefore consult a collaborator-backed state
later without observing a construction-time `None`. `_SessionTurnHandle` in
the same module narrows turn-pointer access for the runner.

When a collaborator needs one more piece of session state, extend the wiring
context deliberately. Avoid a fresh anonymous lambda pile in `build_components` and
avoid importing `Session` at runtime from a lower layer.

## 2.4 Session and Turn State

Session-wide state includes providers, event bus, journal, helper list,
runtime scope, and lifecycle flags. Turn-specific mutable state belongs in
[`TurnContext`](../../src/easycat/session/_turn_context.py):

- turn id and monotonically increasing generation;
- the turn's `CancelToken`;
- STT segments and pending segment futures;
- latency milestones;
- bytes sent, playback marks, and acknowledgements; and
- barge-in timing.

```mermaid
sequenceDiagram
    participant TM as TurnManager
    participant S as Session
    participant T1 as TurnContext generation N
    participant T2 as TurnContext generation N+1

    TM->>S: TurnStarted(turn_id)
    S->>T1: _begin_turn()
    Note over T1: STT futures and playback accounting live here
    TM->>S: new turn after pause or barge-in
    S->>T2: _begin_turn()
    Note over T1: stale callbacks retain old generation
    Note over T2: successor state cannot be mutated by T1 callbacks
```

The generation protects against stale callbacks, but only if code checks or
retains the correct context. Never fetch `session._turn` after an
unbounded await and assume it is the same turn that started the operation.
Capture the `TurnContext` or generation before awaiting.

The builder also creates a `"no-turn"` context for stage calls outside an
active conversation turn. That keeps stage signatures uniform without
pretending idle work belongs to a real turn.

## 2.5 Starting a Session

`Session.start()` is serialized by a lock and is idempotent while already
running. It rejects text sessions and stopped sessions.

The startup order is purposeful:

```mermaid
sequenceDiagram
    participant C as Caller
    participant S as Session
    participant W as WarmupRunner
    participant H as Helpers
    participant T as Transport
    participant R as AudioInput, AudioOutput
    participant X as RuntimeScope

    C->>S: await start()
    S->>W: warm non-transport components
    S->>H: start helpers
    S->>T: connect()
    S->>W: warm transport
    S->>S: create fresh outbound queue
    S->>R: start outbound drain
    S->>R: start ingress
    S->>X: start heartbeat
    S-->>C: running
```

Non-transport warmup occurs before transport connection because connection
may open a live microphone or media stream. Warming a model for several
seconds after that point would fill the bounded ingress queue before its
consumer starts. Transport warmup occurs after `connect()` because it may need
connection-created resources.

If any step raises or startup is cancelled, `_finish_interrupted_start()`
shields an independently owned rollback task until it releases ingress,
outbound, helpers, and the transport. Startup cancellation is
not permission to leak partially opened resources.

Read the ordering tests in
[`tests/session/test_session_start.py`](../../tests/session/test_session_start.py)
and the broader lifecycle scenarios in
[`tests/integration/test_hang_up.py`](../../tests/integration/test_hang_up.py).

## 2.6 Background Task Ownership

Async code is not owned merely because a variable once referenced its task.
[`RuntimeScope`](../../src/easycat/_internal/task_scope.py) retains named tasks until
they are drained, supports group cancellation, and can write scheduled and
terminal journal records. It owns runtime work such as:

- ingress and outbound loops;
- pipeline heartbeat;
- STT pause/commit tasks;
- provider receive loops after their matching STT or TTS finalizer;
- greeting work; and
- post-cutoff barge-in cleanup.

Session constructs an explicit lifecycle root backed by one
`RuntimeSupervisor`/`SurvivorRegistry`. Named child scopes register beneath
that root and share both quotas; a parent drain recursively includes child
work. The audio router's cancellable first-frame transport write is the first
adopted child cohort, so a cancellation-resistant inline send remains anchored
without broadening ownership to unrelated runtime tasks.

Scope teardown policy keeps cooperative token signalling separate from Python
task cancellation. Each member declares graceful and force policies with a
named cohort, optional token signal, `finish` or `cancel` task action, and
optional grace/hard budgets. Those budgets are not literals scattered through
the call sites: every teardown deadline is a named constant in
[`_internal/teardown_budgets.py`](../../src/easycat/_internal/teardown_budgets.py), so all of them
can be read and compared in one place. (Those are *teardown* budgets; the
per-stage STT/agent/TTS deadlines are a different thing, in §4.4.) Teardown synchronously signals every member in a
cohort before awaiting any sibling, then drains cohorts in an explicit phase
order. A hard deadline parks owned work in the shared survivor registry; the
scope reports `closed_with_survivors` until that work settles. Closing a scope
also closes task admission, including callbacks submitted from other threads,
and a force close can supersede an unbounded graceful close without starting a
second concurrent teardown controller.

Non-task teardown steps register as named async finalizers. Their names appear
in the same explicit close sequence as cohorts, so an ordering such as
`outbound` → `transport-disconnect` → `provider-close` is represented without
inventing task-shaped wrappers. An in-flight finalizer is reused when force
supersedes graceful close. Finalizers always retain a typed terminal result;
tasks opt into the same result mode when their caller must preserve raised
cleanup errors. Callers can inspect or pop those results and use `unwrap()` to
apply their existing exception-precedence policy.

`RuntimeScope.run_finalizer()` can invoke a registered finalizer before the
root close begins without closing ordinary task admission. Concurrent callers
share one attempt, a successful attempt is not repeated by the later root
close, and a failed attempt remains visible and retryable.

```mermaid
stateDiagram-v2
    [*] --> Scheduled
    Scheduled --> Completed
    Scheduled --> Cancelled
    Scheduled --> Raised
    Completed --> Drained
    Cancelled --> Drained
    Raised --> Drained
    Drained --> [*]
```

“Fire and forget” is usually a leak in a session runtime. If a task can touch a
provider, transport, queue, journal, or session pointer, its owner must retain
it through terminal cleanup. Use stable task names so bundles can reconstruct
concurrency.

## 2.7 Graceful and Forced Stop

`stop()` is the only public teardown verb:

- `stop(force=False)` lets the reply in progress and confirmed application
  prompt work finish, each within a bound from
  [`_internal/teardown_budgets.py`](../../src/easycat/_internal/teardown_budgets.py), then drains
  and closes the pipeline. The session counts as running until the reply has
  finished, because the outbound drain exits on the first empty queue after
  that.
- `stop(force=True)` cancels turn, text, pipeline, TTS, outbound, and scoped
  work before closing providers.
- `async with session:` calls `stop(force=True)` on exit.

Concurrent calls join the active stop. A force request may supersede a hung
graceful owner. The exact internal order is complex because live work must
finish while the resources it needs are still open:

```mermaid
flowchart TD
    REQUEST["stop(force=...)"]
    OWNER["join or become teardown owner"]
    GATE["refuse new turns\n(graceful: finish the reply)\nmark not running"]
    TURN["finish/cancel prompt, text, preemptive, and turn work"]
    PIPE["stop ingress and STT/TTS work"]
    HELP["stop helpers"]
    OUT["close outbound queue,\nstop outbound drain and heartbeat"]
    TRANS["disconnect transport"]
    TM["shutdown TurnManager"]
    PROV["close agent and audio providers"]
    DEBUG["finalize journal/artifacts\npreserve read-only view"]
    CLOSED["mark closed + optional record_to export"]

    REQUEST --> OWNER --> GATE --> TURN --> PIPE --> HELP --> OUT --> TRANS --> TM --> PROV --> DEBUG --> CLOSED
```

A forced stop cancels the outbound drain earlier, during the pipeline
cancellation step; the later `stop_outbound()` call is idempotent. In both
modes the outbound drain must be stopped before `transport.disconnect()`, or
a pending `send_audio()` could hang on a disconnected transport.

The reviewed partial order, including the force/graceful branch differences,
is pinned by
[`tests/session/test_session_stop_ordering.py`](../../tests/session/test_session_stop_ordering.py)
(`test_stop_preserves_reviewed_partial_order`); change that test and this
diagram together.

Do not move provider or journal teardown earlier to make a timeout look
bounded. Late cleanup tasks may still need them. Do not detach a
cancellation-resistant task and call the session stopped; the owner must
continue to own it or terminate the resource boundary that contains it.

`stop()` runs against every other part of a session, so the tests of its
guarantees are spread over several files. Each of these has a test. Move a test
if you like, but do not delete it without a replacement.

[`test_session_stop.py`](../../tests/session/test_session_stop.py):

- it disconnects the transport, and does nothing to a session that has stopped;
- it closes each provider once, finalizes and closes the journal once, and
  leaves open an outbound queue that belongs to the caller;
- the handlers of an interruption finish while the providers and the journal are
  still open;
- a failed or cancelled stop blocks a restart until it is repeated, and the
  repeated stop closes what is left;
- force takes over from a graceful stop that hangs;
- a stop called from inside a turn cancels the other work, and not itself; and
- a caller that waits for a running stop keeps its own cancellation.

Other files:

- force cancels a start that is still running, and a start that ignores the
  cancellation cannot bring the session back
  ([`test_session_start.py`](../../tests/session/test_session_start.py));
- the closing steps keep their order, and force signals every task before it
  waits for one
  ([`test_session_stop_ordering.py`](../../tests/session/test_session_stop_ordering.py));
- a graceful stop lets a prompt finish and refuses a second one, and force
  cancels it ([`test_prompt_agent.py`](../../tests/session/test_prompt_agent.py));
- a text turn that waited checks again whether the session is stopping
  ([`test_application_turns.py`](../../tests/session/test_application_turns.py));
- early agent work is cancelled before the agent closes
  ([`test_preemptive.py`](../../tests/session/test_preemptive.py));
- a delayed STT commit is cancelled and recorded, and the journal and the bundle
  export still work afterwards
  ([`test_session_journal_accounting.py`](../../tests/session/test_session_journal_accounting.py));
- the session takes its own event handlers off the bus, and no others, also when
  it fails
  ([`test_session_event_bus_playback.py`](../../tests/session/test_session_event_bus_playback.py));
- the emergency export forgets the session
  ([`test_emergency_export.py`](../../tests/session/test_emergency_export.py)); and
- `async with` leaves through a forced stop, and `wait_ended()` returns once the
  stop has finished
  ([`test_async_context_manager.py`](../../tests/session/test_async_context_manager.py)).

The accepted lifecycle contract and postmortem surface are summarized in the
[session lifecycle reference](../reference/session-lifecycle.md). The
force-escalation and prompt cases are tested in
[`tests/session/test_prompt_agent.py`](../../tests/session/test_prompt_agent.py).

## 2.8 Postmortem State

Stopping closes live journal and artifact resources, but the session preserves
a read-only replacement through
[`SessionDebugBackends`](../../src/easycat/session/_debug_backends.py). After a
clean stop:

```python
records = session.journal.read() if session.journal is not None else []
session.export_debug_bundle("runs/call.zip")
```

remain valid. New writes do not. This is why `stop()` has to finalize and
replace backends rather than simply setting references to `None`.
[`tests/session/test_debug_backends.py`](../../tests/session/test_debug_backends.py)
pins that behavior.

## 2.9 Text Sessions

[`create_text_session`](../../src/easycat/config/easy.py) builds the same
agent stage, runner, event bus, and journal concepts with no-op audio
providers and `runtime_mode="text_session"`. It supports `send_text()` and
rejects `start()`.

Text mode is not a separate agent runtime. It is a narrower entrance to the
same bridge and evidence model, which makes it useful for fast agent tests.
Do not add agent behavior exclusively to the audio start path if text turns
should share it.

## 2.10 Lifecycle Pitfalls

- **Reusing a stopped session:** stopped sessions cannot restart. Construct a
  new one.
- **Building in a hot async path:** construction may touch filesystem state or
  load optional models. A server may use `asyncio.to_thread` for synchronous
  construction, then start/use/stop on the owning loop.
- **Sharing live instances:** a provider or stateful bridge usually belongs to
  one session.
- **Closing only the transport:** the agent, provider clients, helpers,
  journal, artifact store, and scoped tasks still need teardown.
- **Cancelling the waiter, not the work:** shielding or retaining an owned task
  is necessary when caller cancellation must not interrupt cleanup.
- **Awaiting the current task:** shutdown callbacks can run from a task they
  are stopping. The lifecycle code explicitly avoids awaiting/cancelling
  itself.
- **Adding another teardown verb:** `close()` and `destroy()` aliases would
  split the public lifecycle contract. Extend `stop()` only with evidence and
  a documented migration.

## Checkpoint

1. Why does `create_session()` return before transport connection?
2. Which file is the authoritative collaborator-construction map?
3. Why are the values in `SessionWiringContext` mostly callables?
4. What prevents an STT future from an old turn resolving a new turn's future?
5. Why must debug backends be replaced rather than merely closed?
6. What makes a background task “owned”?

Previous: [Chapter 1 — The System Map](01-system-map.md).
Next: [Chapter 3 — Audio and Turn-Taking](03-audio-and-turns.md).
