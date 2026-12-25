# Chapter 6 — Runtime, Journals, and Debugging

Voice bugs are often temporal: an endpoint fired early, a stream finished
late, one task cancelled another, or audio crossed a buffer just before a
barge-in. A traceback alone rarely proves that sequence. EasyCat's runtime is
therefore journal-first: live behavior creates structured evidence that can be
queried, bundled, replayed, and compared after the session stops.

## 6.1 Four Observation Layers

The layers have different guarantees:

| Layer | Code | Best question | Durability/privacy |
| --- | --- | --- | --- |
| stdlib logs | [`_internal/logging.py`](../../src/easycat/_internal/logging.py) and module loggers | “What should a human notice now?” | lossy; app-controlled |
| EventBus | [`events.py`](../../src/easycat/events.py) | “What should application code react to?” | live, in-process |
| execution journal | [`journal/`](../../src/easycat/journal) | “What exactly happened in this session?” | structured; light or durable; PII-bearing |
| OpenTelemetry facade | [`_internal/telemetry.py`](../../src/easycat/_internal/telemetry.py) | “How is the fleet behaving?” | low-cardinality, PII-scrubbed |

```mermaid
flowchart TD
    RUNTIME["runtime behavior"]
    LOG["logs\nhuman diagnostics"]
    BUS["EventBus\napplication control"]
    JOURNAL["journal\nforensic truth"]
    OTEL["OTel\nfleet metrics + traces"]

    RUNTIME --> LOG
    RUNTIME --> BUS
    RUNTIME --> JOURNAL
    RUNTIME --> OTEL
```

Do not parse logs for correctness. Do not use the journal as a synchronous
application command bus. Do not put transcripts or session ids into
low-cardinality telemetry. The detailed policy lives in
[`docs/observability.md`](../observability.md).

## 6.2 EventBus Is Live Control

[`EventBus.emit`](../../src/easycat/events.py) invokes matching handlers
inline and awaits asynchronous handlers. Dispatch order is: handlers
for the exact event type first, then handlers for each parent class up to
`Event`; subscription order is preserved only within each of those buckets. The default error
policy logs a handler failure and continues; strict tests can select
`handler_error_policy="raise"`.

Inline dispatch means a slow handler can affect a latency-critical emitter.
Use the slow-handler threshold while diagnosing callbacks and keep
application handlers bounded. Components that own a callback lifecycle should
retain the returned `EventSubscription` and unsubscribe during teardown.

[`SessionJournalSink`](../../src/easycat/session/_journal_sink.py) subscribes
to events and projects them into stable record names. The journal also
receives stage/task detail that never appears on the public bus, so the two
surfaces are not redundant.

## 6.3 Journal Record Model

[`JournalRecord`](../../src/easycat/journal/records.py) carries:

- a monotonically assigned `sequence`;
- session id and optional turn id;
- kind and stable name;
- wall, monotonic, and CPU timing;
- JSON-safe data and optional structured error; and
- optional content-addressed input/output refs.

```mermaid
classDiagram
    class JournalRecord {
        int sequence
        str session_id
        str? turn_id
        JournalRecordKind kind
        str name
        TimingInfo timing
        dict data
        ErrorInfo? error
        str? input_ref
        str? output_ref
    }
    class ExecutionJournal {
        append()
        read()
        slice()
        flush()
        finalize()
        close()
    }
    class JournalView {
        read()
        slice()
        filter_by_stage()
        filter_by_turn()
        follow()
    }
    ExecutionJournal --> JournalRecord
    JournalView --> ExecutionJournal
```

The `ExecutionJournal` protocol in
[`journal/base.py`](../../src/easycat/journal/base.py) is append-only and
must not raise from `append`; backend failures enter degraded mode. Readers
use a read-only `JournalView`. Stable record names shared by producers and
consumers live in [`journal/records.py`](../../src/easycat/journal/records.py)
and schema rules in
[`journal/record_contracts.py`](../../src/easycat/journal/record_contracts.py).

A new field needs a default, so bundles already written in the current format
stay loadable. Renaming a record or changing meaning is a persisted-schema change,
not a private refactor.

## 6.4 Artifacts and Atomic References

Large audio/framework payloads live in an
[`ArtifactStore`](../../src/easycat/journal/artifacts.py). The SHA-256 content
digest is the ref stored on a record:

```mermaid
sequenceDiagram
    participant S as Stage/recorder
    participant A as ArtifactStore
    participant J as ExecutionJournal

    S->>A: put(payload)
    A-->>S: sha256 ref
    S->>J: append(record, input_ref/output_ref)
    Note over S,J: artifact commits before record
```

The order prevents durable records from pointing at payloads that were never
stored. Artifact stores are bounded. When full, they refuse new data rather
than evict still-referenced content and creating dangling refs.

Filesystem artifacts use restrictive permissions and atomic sibling rename.
Blocking stores declare `writes_block`; capture helpers offload them so disk
I/O does not run directly on the audio loop.

## 6.5 Debug Modes

[`session/_build.py`](../../src/easycat/session/_build.py) turns the level of a
[`DebugConfig`](../../src/easycat/session/debug.py), the `debug` of a `VoiceApp`,
into a precise evidence contract:

| Mode | Journal | Stage detail/artifacts | Intended use |
| --- | --- | --- | --- |
| `off` | none | none | lowest overhead, no forensic record |
| `light` | bounded in-memory ring | turn/control/error history; no per-frame capture | default development/operational context |
| `full` | SQLite file | replay-complete configured detail | production incidents and deep debugging |

```mermaid
flowchart TD
    MODE{"debug"}
    OFF["no journal"]
    LIGHT["InMemoryRingBuffer\nbounded capacity"]
    FULL["SqliteJournal\none WAL file per session"]

    MODE -->|off| OFF
    MODE -->|light| LIGHT
    MODE -->|full| FULL
```

Light-mode eviction is observable through dropped-record counts and synthetic
follow gaps. Full-mode durability, clean-close, recovery, and retention are
specified in [Observability](../observability.md#files-and-space).

Debug level, capacity, retention, redaction, and audio
capture consent are orthogonal. Increasing debug detail does not override
capture consent.

## 6.6 Privacy Model

Raw journals contain transcripts, agent output, tool arguments, provider
responses, and call context needed for faithful debugging. Treat them as
sensitive.

```mermaid
flowchart LR
    LIVE["live content"]
    WRITE{"DebugConfig.redaction"}
    RAW["secret-redacted,\nreplay-rich journal"]
    PII["irreversibly\nPII-redacted journal"]
    VIEW["CLI/debug view\nshare-safe projection"]
    PACK["coding-agent\ncontext pack"]

    LIVE --> WRITE
    WRITE -->|secrets| RAW
    WRITE -->|pii| PII
    RAW --> VIEW
    PII --> VIEW
    VIEW --> PACK
```

The default write policy removes credentials while retaining replay-critical
content. `DebugConfig(redaction="pii")` is an explicit irreversible choice.
Redacted CLI output and coding-agent exports apply another share-safe
projection regardless of raw policy.

Audio capture is a separate consent policy. The decision is stamped at
ingress and survives buffering. Capturing an AEC reference is a further
explicit, decimated diagnostic opt-in because per-frame writes would add
pressure and sensitive audio.

Redaction rules live in
[`redaction.py`](../../src/easycat/redaction.py). Contract
tests guard cassettes and provider metadata against credentials.

## 6.7 Task and State Evidence

Stages record input/output boundaries, but concurrency needs its own evidence.
`RuntimeScope.create_journaled_task()` writes:

```mermaid
stateDiagram-v2
    [*] --> task_scheduled
    [*] --> task_rejected
    task_scheduled --> task_completed
    task_scheduled --> task_cancelled
    task_scheduled --> task_raised
```

The turn manager journals each ordinary lifecycle transition with from-state,
to-state, reason, and turn id. `reset()` returns to IDLE silently (`observe=False`), so a turn can end with no closing
`turn_state_changed` record; corroborate with `turn_ended`, `stt_final`, and
task terminal records. Agent recorders add framework unit entry/exit, tool
phases, handoffs, state commits, and cancellation boundaries. Together these
records let a bundle answer not just “what output appeared?” but “which
concurrent task and decision caused it?”

Stable task and record names matter. Python object ids and wall-clock-only
labels do not survive replay.

Scope terminal results complement journal evidence when teardown code must
preserve an exception for its direct caller. The scope keeps the result of each
finalizer, with its owner, name, and terminal status.

## 6.8 Bundles

[`export_debug_bundle`](../../src/easycat/bundles/export.py) snapshots a session
into:

```mermaid
flowchart TD
    SESSION["live or cleanly stopped session"]
    MANIFEST["manifest.json\nversions + safe config + drop count"]
    RECORDS["journal.ndjson"]
    BLOBS["artifacts/<sha256>.bin"]
    ZIP["portable RunBundle archive"]

    SESSION --> MANIFEST
    SESSION --> RECORDS
    SESSION --> BLOBS
    MANIFEST --> ZIP
    RECORDS --> ZIP
    BLOBS --> ZIP
```

[`RunBundle`](../../src/easycat/bundles/bundle.py) validates archive paths,
artifact hashes, limits, format versions, and manifests. It can load exported
archives or recover a raw SQLite journal plus artifacts. A bundle can filter
by stage, turn, or sequence range.

Export reads a stable record/artifact snapshot or surfaces a gap. It must not
silently claim that a racing partial snapshot is complete. Writes use an
atomic final rename and reject overwriting unless explicitly requested.

`record_to=` exports automatically on clean stop. Emergency export is an
explicit process-level opt-in with one shared hook registry, not a default
global side effect.

### Reviewer annotations live beside the bundle

A reviewer triaging a captured call wants to record a verdict — pass/fail, a
failure type, a 1-5 score, a note. The journal behind a served bundle is opened
`mode=ro`, so appending the verdict there would be a silent no-op; writing it
into the journal anyway would make the record lie about what the session
observed.

[`bundles/annotations.py`](../../src/easycat/bundles/annotations.py) therefore keeps
verdicts in a JSON **sidecar** at `<bundle>.annotations.json`, a flat
`{turn_id: record}` map so both the debugger SPA and `easycat show` can
hydrate a per-turn verdict in O(1). Writes are read-modify-write under a file
lock with an atomic temp-file rename, mirroring `bundles/export.py`, so a crash
mid-write cannot corrupt an existing sidecar. The module also owns the
failure-type taxonomy (`FAILURE_TYPES`); the SPA hard-codes the same strings and
a parity test keeps the two in lockstep.

The rule this encodes: **evidence is immutable, judgement is not.** Anything a
human decides after the fact belongs beside the bundle, never inside it.

## 6.9 Replay

[`bundles/replay.py`](../../src/easycat/bundles/replay.py) reads a recording
back. It never runs a stage, a provider, a model, or a tool, so it says what
happened and not what the current code would do.

| Call | Returns |
| --- | --- |
| `RunBundle.replay()` | one `ReplayFrame` per record, in recorded order, with the artifact bytes the record refers to |
| `RunBundle.replay_audio()` | the audio the TTS provider produced, including speech an interruption cut off before it played |
| `RunBundle.replay_stt_audio()` | the audio the session sent to STT |

`replay()` takes an inclusive sequence range and a set of stages. The audio
calls raise `ReplayError` when a record refers to audio the bundle does not
contain, so a truncated recording cannot pass for a complete one.

`easycat promote` copies one turn into its own bundle and prints a test
that checks that recording. To test new code against an old turn, feed the
recorded input to your agent or recognizer in a test of your own.

See [`tests/bundles/test_replay.py`](../../tests/bundles/test_replay.py) and
[`tests/bundles/test_replay_and_bundle.py`](../../tests/bundles/test_replay_and_bundle.py).

## 6.10 Debugger and CLI

The CLI and browser debugger are projections over the same records, serializer,
and bundle model:

- `easycat list` finds recordings, and `easycat show` sums one up;
- `easycat latency`, `easycat diff`, and `easycat replay` look closer;
- `easycat grep` and `easycat tail` search and follow a journal, without showing
  what was said;
- `easycat export` and `easycat promote` write a copy for somebody else, or for a
  test; and
- `easycat debug` opens the browser debugger.

The debugger server is in [`debugger/`](../../src/easycat/debugger). Its leaf
modules separate source adapters, record filtering, audio coercion, and AEC
diagnostics. It is loopback-only by default; remote exposure is a security
decision, not a convenience flag to add to examples.

`bundles/serialize.py` is the canonical record/config-to-JSON walk shared by
exports and the debugger. Adding a second serializer would let live and
postmortem views disagree.

## 6.11 A Forensic Workflow

When a report says “the bot cut me off and then spoke over me”:

1. Get the journal/bundle and confirm whether records were dropped.
2. Run a summary and issues rollup:

   ```bash
   uv run easycat show PATH --issues
   ```

3. Identify the affected turn and inspect `turn_state_changed`,
   VAD start/stop, STT final, smart-turn, interruption, bot speaking, and
   playback-ack records.
4. Inspect scheduled/completed/cancelled task pairs for the turn.
5. Compare audio positions and playback evidence, not just timestamps.
6. Filter stage records to determine whether the fault entered at transport,
   audio processing, VAD, STT, agent, TTS, or playback.
7. Cut the turn out into its own bundle:

   ```bash
   uv run easycat promote PATH TURN_ID --out regression.bundle
   ```

8. Write the smallest deterministic failing test before changing timing
   constants.

This evidence order prevents tuning a silence threshold to hide a stale task
or format bug.

## 6.12 Runtime and Debugging Pitfalls

- **Using logs as a contract:** logs are intentionally lossy and human-facing.
- **Using EventBus as storage:** it disappears with the process.
- **Treating raw bundles as share-safe:** transcripts and tools are sensitive.
- **Appending before artifact commit:** creates dangling durable refs.
- **Evicting referenced artifacts:** leaves retained records without their audio.
- **Adding record fields without defaults:** bundles already written stop loading.
- **Ignoring ring-buffer gaps:** absence of a record is not proof when
  eviction occurred.
- **Running blocking artifact writes on the audio loop:** diagnostics become
  the latency bug.
- **Running tools from a debug command:** it can repeat production side
  effects.
- **Duplicating serialization/filter rules:** CLI, debugger, and bundle views
  drift.
- **Closing the journal before owned cleanup:** final cancellation/error
  evidence disappears.

## Checkpoint

1. Which observation layer should drive application behavior?
2. Why does a journal record reference an artifact only after `put()`?
3. What evidence disappears in light mode, and what remains?
4. Why are redaction and retention separate knobs?
5. What does replay run?
6. How would you prove that a missing event was actually never emitted rather
   than evicted?

Previous: [Chapter 5 — Providers, Stages, and Extensions](05-providers-and-extensions.md).
Next: [Chapter 7 — Transports and Production Servers](07-transports-and-production.md).
