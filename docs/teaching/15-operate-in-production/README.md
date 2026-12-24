# Chapter 15 — Operate in production

<!-- BEGIN auto:navigation -->
**Progress: 16 of 16** · [← Chapter 14 — Bring your own agent](../14-bring-your-own-agent/) · [Ladder index](../) · [Progress worksheet](../PROGRESS.md) · [Exercises](./EXERCISES.md)
<!-- END auto:navigation -->

> One call works. Now forty people call at once, one of your customers says the bot went quiet, and
> you want to install a new version without hanging up on anybody.

<!-- BEGIN auto:spaced-retrieval -->
<details markdown="1">
<summary>Warm-up from Chapter 13 — Swap Providers AND Transports (optional, one minute)</summary>

Answer from memory, then run the check:

A bot waits 500 ms to be sure the caller has finished. Its STT delivers the final text after
300 ms. If you buy an STT that needs only 30 ms, how much sooner does the bot answer?

```bash
uv run python docs/teaching/13-swap-providers-and-transports/critical_path_probe.py
```

</details>
<!-- END auto:spaced-retrieval -->

## A phone call is not a web request

A web server answers a request in a tenth of a second and forgets it. If something goes wrong, the
browser asks again. Any server can answer, because nothing is remembered between two requests.

A call is different in every one of these points:

- **It lasts.** Five minutes is normal, and during all of it a new piece of sound arrives 50 times a
  second.
- **It has a memory.** The conversation, the half-finished sentence in the STT and the reply waiting
  to be played live in one process. You cannot move them to another server.
- **It cannot be repeated.** If the process dies, the caller hears the line go dead.
- **It cannot wait.** A page that takes two seconds is slow. A bot that says nothing for two seconds
  is broken.

The rest of this chapter follows from that list.

## Prerequisites

- [Chapter 11](../11-journal/) for reading journals and [chapter 12](../12-evals-and-latency/) for
  percentiles.
- `uv sync --extra quickstart --extra debugger --group dev`. The `debugger` extra is for the browser
  view of a recorded call.
- `OPENAI_API_KEY`. Check it with `uv run easycat doctor`, or
  `uv run easycat doctor --env-file .env` if it lives in `.env`; in that case also
  add `--env-file .env` after `uv run` in the commands below.
- Live runs may incur charges and send your audio and transcripts to OpenAI: review your billing and
  usage limits and the provider data-handling policies, and use non-sensitive test content.

Only `main.py` needs the key. The probes and the incident below run with `uv sync --group dev`
alone.

## Run it

```bash
uv run python docs/teaching/15-operate-in-production/main.py
```

Say a few sentences and press Ctrl-C. The script holds your one call the way a server holds many.
When the call is over it reads the journal, saves a bundle, and prints the commands that measure it
and open it in the browser.

## One session per call

A `Session` belongs to one caller. It has its own connection to the STT, its own history and its own
journal. You build a new one for each call and never use one twice, because the second caller would
inherit the first one's conversation.

What belongs to a session has to be closed with it: sockets, tasks, the journal file. The safest way
to write that is a block:

```python
async with session:
    await wait_for_shutdown_signal(session)
```

Whatever happens inside, an exception included, leaving the block stops the session, and it does so
at once. That is the safety net. On Ctrl-C you will not notice it, because `wait_for_shutdown_signal`
first calls the gentler `session.stop()` itself. The ways to end a call differ in what the caller still
hears:

| You write | A reply that is being spoken |
|---|---|
| `async with session:` or `await session.stop(force=True)` | is cut off |
| `await session.stop()` | is finished, for up to ten seconds; the caller cannot interrupt it any more |
| `end_call()` in the agent ([chapter 14](../14-bring-your-own-agent/)) | is finished, however long it is |

`stop()` has nothing to wait for if the bot has nothing to say, if the caller is speaking, or if the
caller has hung up. Then it ends the session right away.

A server has many of these blocks open at once and needs a list of them. That is `SessionManager`:

```python
manager = SessionManager()


async def handle_call(call_id, connection):
    session = build_session(connection)
    async with manager.connection(call_id, session):
        await connection.wait_closed()
```

The manager starts the session, keeps it under its key while the call lasts, and calls
`session.stop()` at the end. If the start fails, the key is free again. If a *stop* fails, the key
stays taken, so that you can see the session and try again. At shutdown, `stop_all()` stops everyone
and reports which ones failed.

## Everyone shares one loop

Forty calls do not need forty threads. Python's event loop runs one small piece of work at a time: a
frame for caller A, a frame for caller B, a word from the model for caller C. Each piece takes a
fraction of a millisecond and then gives way at the next `await`. Most of a call is waiting, so this
works well.

It works as long as everybody gives way. Suppose caller B asks about an order, and your tool uses an
ordinary blocking database driver that takes 1.2 seconds:

```python
async def look_up_order(order_id):
    return database.query(order_id)  # no await: the loop stands still
```

The word `async` in front does not help. For 1.2 seconds Python does nothing else, and that includes
caller A, who has never heard of your database.

<!-- BEGIN auto:offline-checkpoint -->
> **Try it now, no microphone or API key needed.**
>
> **Predict:** Caller B's agent waits 1.2 seconds for a database. Under which of the three ways
> of writing that wait does caller A's call freeze too?
>
> ```bash
> uv run python docs/teaching/15-operate-in-production/neighbour_stall_probe.py
> ```
>
> **Look for:** only `blocking call` leaves caller A without service for more than 1,200 ms, and
> caller A's own journal shows the loop lag.
>
> **Then explain:** Explain why caller A suffers although nothing in caller A's code is slow.
<!-- END auto:offline-checkpoint -->

One run gave these numbers:

| Caller B's lookup | Longest time caller A was ignored | Loop lag in A's journal |
|---|---:|---:|
| `await` on an async client | 22 ms | 2 ms |
| a blocking call | 1,219 ms | 653 ms |
| the same call in a thread | 23 ms | 2 ms |

Caller A should be served every 20 ms, and in the second row nobody listened or spoke to A for over
a second. Every other caller in the process had the same second.

The repair is short. Use an async client if there is one. Otherwise hand the call to a thread and
wait for that:

```python
async def look_up_order(order_id):
    return await asyncio.to_thread(database.query, order_id)
```

This is for calls that *wait*. A long calculation in Python keeps the interpreter busy even from a
thread, so put that into another process.

The last column is how you find out. Once a second EasyCat sets an alarm for itself and notes how
late it went off, as `loop_lag_ms` in a `pipeline_heartbeat` record. Normal is a few milliseconds.
The number is smaller than the stall, because the loop froze in the middle of a second. A stall of
half a second can fall between two alarms and leave no trace, so a clean heartbeat is a good sign
and no proof.

## Turning callers away, and turning the server off

Each call costs some processor time, memory and an open connection to every provider. Above some
number, all calls get worse together. Where that is depends on your providers and your tools. The
[Docker guide](../../deployment/docker.md) starts with about ten sessions per vCPU and tells you to
measure.

What do you do with caller number eleven? A web server would let the request wait. A caller who
waits hears silence, and cannot tell a queue from a dead line. So **refuse at once**: a "busy"
answer lets the phone system try another server or play an announcement. Decide it before you build
a session, since building one already uses the resources you are short of. To serve more people you
start more processes, and each call stays in the process that answered it.

The other hard moment is a new version. Kill the process, and forty people are cut off in
mid-sentence. Instead you **drain** it:

1. Tell the load balancer "no new calls here, please". The process is still healthy, it is only not
   *ready*. That is why servers have two health checks, one for "am I alive" and one for "may I have
   more work".
2. Let the current calls end by themselves, up to a limit.
3. Stop what is left, with the `stop()` that lets a reply finish. Then close what the calls were
   using: database pools, shared clients. In the other order, the last callers lose their database
   while they are still talking.

Calls that last five minutes need a limit of more than five minutes, so rolling out a new version
takes longer than you are used to from web servers.

## Metrics say that, journals say why

You need two kinds of information, and one cannot replace the other.

**Metrics** are numbers about everybody: running calls, refused calls, errors per minute, the P95 of
the first sound, the loop lag. They are small, you keep them for months, and an alarm can watch
them. They cannot tell you what happened in one particular call at 14:02.

**Journals** are everything about one call: each transcript, each decision, each wait. They answer
exactly that question, and they are far too big and too private to put on a dashboard.

The connection between them is the session ID. Write it into your call log next to the phone
system's own ID, so that "the call at 14:02" leads you to one journal. Do not make it a label on a
metric: each call would become a new time series, and the metrics system would choke on them.

How much a journal keeps is up to `debug`, and you have to choose before the incident:

| `debug=` | Kept | After a crash |
|---|---|---|
| `"off"` | nothing | nothing |
| `"light"` | the latest 10,000 records, in memory | lost |
| `"full"` | everything, with audio, on disk | still there |

When a session stops normally, its journal stays readable in both cases, although the sockets and
providers are gone. That is how `main.py` can export its bundle after the call. Exercise 4 looks at
the difference after a crash.

## One incident, from complaint to cause

A customer writes: "I asked your bot when you close, and it said nothing for ages." This script
produces that call. It runs two callers in one process and saves a bundle for each:

```bash
uv run python docs/teaching/15-operate-in-production/incident.py
```

**First, is it true?** Look at the waits in caller A's call.

```bash
uv run easycat latency docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle
```

```text
 turn         vad->stt  stt->req  req->token  token->tts  vad->tts
 turn-0001        62.6     140.0       251.2       117.9     571.6
 turn-0002        61.0     140.4      1550.0       102.6    1854.0
 turn-0003        61.2     139.8       250.8       102.3     554.2
```

It is true. The second answer took 1.9 seconds instead of 0.6, and all the extra time is in
`req->token`, the wait for the agent's first word. So the model was slow that time. Many
investigations end there.

**Was it the model?** If the whole process had stood still, the wait would look the same. The
heartbeat can tell the two apart. This command searches for a lag of 100 ms or more:

```bash
uv run easycat journal grep docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle \
  --regex --query 'loop_lag_ms\D+\d{3}' --json
```

```text
"turn_id": "turn-0002-972be49d",
"name": "pipeline_heartbeat",
"data": {"loop_lag_ms": 554.104, ...}
```

One match, in just that turn. The model is innocent. Even if its answer had arrived, nobody was free
to read it.

**Who stopped the loop?** Nothing in caller A's journal can say, because caller A did nothing wrong.
So look at who else was in the process at the time. The output above shows no clock, but every record
carries one, `timing.wall_ns` ([chapter 11](../11-journal/)). On a busy server you would compare it across
all the calls, with `load_bundle(path).records()` in Python. Here only one other call was running, so the
search is short:

```bash
uv run easycat journal grep docs/teaching/15-operate-in-production/runs/incident/caller-b.bundle \
  --query look_up_order
```

```text
 seq  turn       name                detail
  73  turn-0002  tool_phase_changed  tool_name=look_up_order; call_id=lookup-1; phase=start
  74  turn-0002  tool_phase_changed  tool_name=look_up_order; call_id=lookup-1; phase=result
```

Caller B asked about an order. The lookup is a blocking call, which you find by reading `ShopAgent`
in [`incident.py`](./incident.py).

**Did the fix work?** Replace the call with `await asyncio.to_thread(time.sleep, 1.4)`, record again
under another name, and compare:

```bash
uv run python docs/teaching/15-operate-in-production/incident.py --name fixed
uv run easycat diff docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle \
  docs/teaching/15-operate-in-production/runs/fixed/caller-a.bundle
```

Caller A's second turn is about 1,300 ms faster, and the other two are the same. Caller B still
waits for the lookup. That is B's own question, and what B should hear in the meantime is a matter
for [chapter 7](../07-tools/).

Notice what made this possible. Both calls had a journal, the journals of *other* calls were still
there, and you could tell which calls had been in the same process.

## Keep it from coming back

The next blocking call will be written by somebody who has not read this page. Let a machine look at
the number. `latency_gate.py` reads the output of `easycat latency PATH --json` and fails if a
percentile is over your limit:

```bash
uv run easycat latency docs/teaching/15-operate-in-production/runs/incident/caller-a.bundle --json \
  | uv run python docs/teaching/15-operate-in-production/latency_gate.py \
      --metric 'vad->tts' --percentile p95 --max-ms 1000 --min-samples 3
```

```text
{"max_ms": 1000.0, "metric": "vad->tts", ..., "observed_ms": 1854.0, "reason": "over_budget", "status": "fail"}
```

Look at the P95 and not at the middle value: P50 here is 572 ms, and by that number nothing
happened. The gate also fails if there are too few turns to judge, because a missing measurement
should not look like a good one. Use at least twenty turns in earnest.

## Recordings of people

A bundle contains what somebody said to you, and with `debug="full"` also how it sounded. Names,
addresses and card numbers get spoken in calls. Decide these things before the first customer calls,
together with whoever is responsible for privacy where you work:

- **Do callers know?** Many places require you to tell them that they are recorded, or that they
  talk to a machine.
- **What do you store?** `journal_redaction="secrets"`, the default, removes API keys and keeps the
  transcripts. `"pii"` also removes transcripts, prompts, phone numbers and links, and they cannot
  be brought back. `capture_audio=False` never stores sound.
- **For how long?** By default old journals are packed into an archive folder.
  `journal_retention="delete"` removes them.
- **Who can open it?** The debugger has no login and belongs on `127.0.0.1`. For a colleague or a
  coding agent, make a redacted copy with `uv run easycat bundles export PATH`.

## How EasyCat does it

You do not have to build the server parts of this chapter yourself. `VoiceServer` puts them around
your agent for calls from a browser or over a WebSocket:

| You need | In `VoiceServer` |
|---|---|
| one session per call | a factory you provide, and a `SessionManager` inside |
| to refuse callers early | `max_sessions`. The default of 64 is far too many for a small server, so set what you measured, for example 10 on one vCPU. Above it, a WebSocket is closed with code 1013 and a WebRTC offer gets a 503 |
| two health checks | `/health/live` and `/health/ready`; the second says `at_capacity` or `draining` |
| to drain | `drain_mode="await_natural_end"` and a `drain_timeout_s` that fits your calls |
| metrics | `/metrics` counts sessions, requests and refusals as JSON; latencies and the loop lag go out through OpenTelemetry |
| no open door | it does not listen beyond this machine without a login |

Mind the default for draining. `drain_mode="stop_sessions"` does not wait for callers to finish: every
call ends after the reply that is being spoken, or at once if there is none. And `drain_timeout_s` is 30
seconds, less than most calls.

The [multi-caller chapter](../../using-easycat/09-multi-caller/) shows the code, and
[production operations](../../using-easycat/11-production-ops/) and
[running production servers](../../deployment/production-servers.md) cover the deployment. For phone
calls, start from [`examples/twilio_app.py`](../../../examples/twilio_app.py). If you build your own
server, [`examples/ws_supervisor_server.py`](../../../examples/ws_supervisor_server.py) uses
`manager.connection(...)` as shown above.

## The `easycat` CLI

You have used several commands so far. These are the questions you will ask most often:

| Question | Command |
|---|---|
| Is this computer set up? | `uv run easycat doctor` |
| Which turn was slow, and where? | `uv run easycat latency PATH` |
| What happened in this call? | `uv run easycat inspect PATH` |
| Where is this word, tool or error? | `uv run easycat journal grep PATH --query TEXT` |
| Is the new version better? | `uv run easycat diff OLD NEW` |
| Can I listen to it? | `uv run easycat debugger serve PATH` |
| What does this error code mean? | `uv run easycat explain CODE` |
| Something is wrong. Where do I start? | `uv run easycat explain troubleshooting` |

<details markdown="1">
<summary>Every command, with a sentence on each</summary>

From this repo, run CLI commands through `uv run` so they use the
checked-out EasyCat package and virtualenv. In an installed app
environment, drop the `uv run` prefix.

```bash
$ uv run easycat
EasyCat — voice bot framework

  Scaffold
    console     Try the keyless offline console (--live explicitly enables a provider)
    init        Scaffold a new project from a template
    doctor      Check local readiness, configured credentials, and provider network liveness
    serve       Serve the browser playground or a manifest-backed VoiceServer
    plan        Show the provider/capability plan for a manifest profile

  Debug with the journal
    bundles     List captured debug bundles and crash dumps
    debugger    Open the browser debugger for a captured call
    inspect     Summarise a debug bundle or SQLite journal
    replay      Replay a debug bundle or SQLite journal
    latency     Summarise critical-path latency percentiles for a bundle
    diff        Diff two bundles turn-by-turn for milestone regressions
    journal     Search and tail captured journals and crash dumps
    tail        Live-tail a SQLite journal as it grows
    explain     Route a call problem by symptom, or look up an error code

  Validation
    validate    Run validation checks and inspect validation reports

  Docs and guidance
    docs        Show docs for learning, maintenance, validation, and operations

Run easycat <command> --help for command-specific options.
Run easycat docs for learning, maintenance, validation, and operations routes.
Run easycat docs --json for machine-readable docs routes, audiences, and command hints.
Run easycat explain <code> for errors.
Run easycat explain json-schema for CLI JSON.
```

- **`uv run easycat console`** — tries EasyCat in your terminal with no API
  keys (`src/easycat/cli/console.py`): a keyless interactive text loop with
  an echo agent that ignores ambient provider credentials, always ending with
  an exported debug bundle path and a replay hint. Add `--voice-demo`
  (`uv run easycat console --voice-demo`) to run one scripted no-key turn
  through the full audio pipeline. Live OpenAI traffic is an explicit opt-in:
  `--live` uses voice when a microphone works and otherwise falls back to a
  live text session.
- **`uv run easycat init my-agent`** — scaffolds a new project from a template
  (`src/easycat/cli/scaffold/`). The fastest path from empty dir
  to a running session. Run `uv run easycat init --list-templates` first when
  you need to compare transports and agent frameworks; the list includes
  base `easycat[...]` package requirements and extras, required environment
  variables, optional environment knobs, generated files, and copyable
  create/preflight/check/fix/docs/json-schema/run commands for each template
  (`uv run easycat init --list-templates --json` emits the
  same template catalog and post-scaffold command previews).
- **`uv run easycat doctor`** — reports Python/EasyCat versions, provider
  credentials and reachability, optional `onnxruntime`, the audio resampling
  backend, the dev-profile microphone, journal writability, and disk space
  (`src/easycat/cli/diagnose/doctor.py`). Use
  `--environment production` to omit the local-microphone probe and
  `--provider <name>` to require and probe one provider. If a scaffolded app
  stores keys in `.env`, run `uv run easycat doctor --env-file .env`; add `--json`
  (`uv run easycat doctor --json`,
  `uv run easycat doctor --env-file .env --json`) for parseable first-run
  environment checks.
- **`uv run easycat serve`** — serves the browser voice playground on
  localhost (`src/easycat/cli/serve.py`): one command that wires
  `EasyConfig.browser()` to the bundled WebRTC client and prints an
  `Open http://localhost:8080` URL, with live transcript, interruption
  indicator, and per-turn latency readout in the page. Needs an OpenAI
  key; a non-loopback `--host` requires `--token` (or
  `EASYCAT_SERVE_TOKEN`). Put a remote browser serve behind TLS and pass its
  HTTPS origin with `--public-url` (or `EASYCAT_SERVE_PUBLIC_URL`); EasyCat
  will not print a token-bearing direct-HTTP link.
- **`uv run easycat plan`** — resolves an `easycat.toml` profile into its
  provider/capability plan across all seven pipeline roles
  (`src/easycat/cli/plan.py`), reporting the selected provider per role plus
  any missing API keys or optional extras — without instantiating providers.
  It is the side-effect-free, ahead-of-deploy counterpart to a server's
  `/health/ready` check; add `--json` (`uv run easycat plan --json`) for the
  standard machine-readable envelope, and `--profile` to plan a non-default
  `[voice.<profile>]`. Roles the session does not build, such as a
  `noise_reducer` nobody enabled, are reported as `off`, and their extras are
  not counted as gaps. If the profile's STT ends turns itself, the `vad` role
  is marked `barge_in_only`: without a VAD the session still runs, so a missing
  extra is a warning there.
- **`uv run easycat docs`** — prints the maintained docs map and route
  descriptions so installed users can jump to quickstart, examples, teaching
  chapters, architecture and maintenance guides, deployment, observability,
  and validation reference material.
  Use `uv run easycat docs --audience operators` for the production and
  observability route set, or
  `uv run easycat docs --audience operators --json` when automation needs
  parseable operator-facing routes; `uv run easycat docs --json` emits the
  same route map with command hints and audience labels. Replace uppercase or
  angle-bracket placeholders such as `PATH` or `<session_id>` before running
  those hints. Coding agent? Use the root
  [AGENTS.md](../../../AGENTS.md) for repository coding rules; use
  [llms.txt](../../../llms.txt) for machine-readable docs route discovery or
  run `uv run easycat explain json-schema`.
- **`uv run easycat explain <code>`** — looks up an error code in the
  registry (`src/easycat/cli/diagnose/explain.py`). When
  `EasyCatError` raises with `code="EASYCAT_E203"`, this is where
  you find out what that means. `uv run easycat explain json-schema`
  documents the standard `--json` envelope and command-specific success and
  error fields.
- **`uv run easycat bundles list`** / **`uv run easycat bundles show <path>`** —
  list captured bundles and crash dumps, then summarize a debug bundle or
  SQLite journal from the shell.
- **`uv run easycat debugger serve <path>`** — open the browser debugging UI
  for a captured bundle or SQLite journal.
- **`uv run easycat bundles export <path>`** — write a redacted context pack
  that a coding agent can read without copying raw journal payloads.
- **`uv run easycat inspect <path>`** — friendly alias for
  `uv run easycat bundles show <path>` for bundles and SQLite journals.
- **`uv run easycat replay <path>`** — replay a debug bundle or SQLite
  journal from the shell. It defaults to artifact fidelity and denies
  recorded tool frames unless you choose `--tool-policy stub` or
  `--tool-policy allow`; the CLI itself never invokes external tools.
- **`uv run easycat latency <path>`** — summarise critical-path latency
  percentiles (p50/p90/p95/p99) for a bundle or SQLite journal, splitting the
  pipeline dispatch wait from the model's first-token time so you can tell a
  slow pipeline from a slow model.
- **`uv run easycat diff <path-a> <path-b>`** — diff two bundles turn by turn,
  surfacing milestone and transcript deltas so you can see which segment
  regressed between a baseline ("before") and a comparison ("after") run.
- **`uv run easycat journal grep <path> --query TEXT`** / **`uv run easycat journal
  follow <path>`** / **`uv run easycat journal promote <path> TURN_ID --out FILE`** —
  full-text search a journal or bundle, live-tail a SQLite journal as it grows,
  or promote a single turn from either source into a replayable, self-contained
  regression bundle. Every emitted line is redacted.
- **`uv run easycat tail <path>`** — live-tail a SQLite journal as it grows; a
  short alias for `uv run easycat journal follow <path>`.
- **`uv run easycat validate quick`** — deterministic local validation
  for normal PR work. `uv run easycat validate quick --json` emits the
  current quick validation run inside the
  standard CLI envelope.
- **`uv run easycat validate socket`** — localhost socket integration
  validation.
- **`uv run easycat validate stress`** — local stress validation and
  saturation-signal capture.
- **`uv run easycat validate contracts`** — offline provider,
  protocol, and bridge contract validation. Use
  `uv run easycat validate contracts --json` for a parseable contract run.
- **`uv run easycat validate latency --smoke`** — low-cost live latency
  probe; use `--sweep` for the broader condition matrix.
- **`uv run easycat validate live`** — live provider canaries and
  capability reports.
- **`uv run easycat validate release`** — build the package, install the
  wheel into a clean temporary venv, verify it outside the source tree, and
  run the release validation gates through the installed package.
  `uv run easycat validate release --json` emits the
  installed-wheel validation result inside the standard CLI envelope.
- **`uv run easycat validate report .easycat/validation/latest.json`** —
  render a concise summary of the latest saved validation report;
  `uv run easycat validate report .easycat/validation/latest.json --json`
  re-emits the saved report inside that same envelope. Use
  `.easycat/validation/runs/<run_id>/report.json` for a specific older run.

`easycat debugger serve` is the offline operator surface for captured
bundles and SQLite journals. Use `serve_session(...)` from Python when
the debugger must stay attached to a live in-process `Session`.

</details>

## Try breaking it

1. In `neighbour_stall_probe.py`, set `LOOKUP_S` to `0.3`. Caller A is still ignored for a third of
   a second. What does the loop lag say now?
2. In the same probe, give both calls the key `"caller-a"`. What does the manager do with the second
   one, and what would happen to the first caller if it replaced the session instead?
3. With a key and a microphone: run `main.py`, ask for a story and press Ctrl-C while the bot is
   telling it. Which row of the table under "One session per call" did you get? Look up
   `wait_for_shutdown_signal` in `src/easycat/helpers.py` to see why.

<!-- BEGIN auto:practice-handoff -->
## Practice

Work through [the exercises](./EXERCISES.md), then answer the self-check at the end
of that page without looking back here.
<!-- END auto:practice-handoff -->

## The ladder, complete (really)

You started with a list of numbers from a microphone. Since then you have turned sound into text
while somebody was talking, decided when they had finished, spoken a sentence before the next one
was written, stopped when they interrupted, and removed the bot's own voice from its ears. You
measured all of it, exchanged every part, and kept one caller from silencing another.

When something goes wrong with a bot you have never seen, these questions will get you far:

- Which of the waits is it: the end of the turn, the STT, the agent, the voice, or the line?
- What did the caller hear, as opposed to what the agent wrote?
- What does the journal say happened, and which record would show that you are wrong?

From here, the [feature ladder](../../using-easycat/) builds applications with the parts you now
understand, [extending EasyCat](../../extending/) is for writing your own provider, transport or
bridge, and the [architecture page](../../architecture.md) maps the code.

## What changed in the code

Compared with chapter 14's `main.py`:

- The custom agent, the actions and the output processors are gone. This chapter is about what
  surrounds the agent.
- `build_session()` makes a fresh session, so that a server could call it once for each caller.
- `SessionManager.connection(key, session)` replaces `async with session:`.
- After the call, the script reads the stopped session's journal and counts the events.
- It prints one more command, which opens the bundle in the browser debugger.

<!-- BEGIN auto:diff prev=14-bring-your-own-agent src=main.py trim_blank_context=true -->
<details markdown="1">
<summary>Every line that changed since <code>14-bring-your-own-agent/main.py</code></summary>

```diff
--- docs/teaching/14-bring-your-own-agent/main.py
+++ docs/teaching/15-operate-in-production/main.py
@@ -1,15 +1,9 @@
-"""Chapter 14 — bring your own agent.
+"""Chapter 15 — operate in production.

-Chapter 13 handed EasyCat an agent built with the OpenAI Agents SDK. This script uses
-the same audio pipeline with a plain Python class as the agent. The class:
-
-1. streams its reply, so the first sentence can be spoken while the rest is written;
-2. stops writing when the caller interrupts, and corrects its own history afterwards;
-3. hangs up when the caller says goodbye, after the farewell has been spoken.
-
-Three output processors also adjust each piece of text just before the TTS reads it.
-
-    uv run python docs/teaching/14-bring-your-own-agent/main.py
+Run one live call the way a server runs many: a ``SessionManager`` starts the session,
+holds it under a key while the call lasts, and stops it when the call ends. Afterwards the
+journal can still be read, so the script counts what happened, saves a bundle, and prints
+the commands that open it.

 Dependencies:
     uv sync --extra quickstart --group dev
@@ -26,29 +20,19 @@
 import os
 import shlex
 import time
-from collections.abc import AsyncIterator
 from pathlib import Path
-from typing import TYPE_CHECKING

 from easycat import (
     EasyConfig,
+    JournalRecordKind,
     LocalTransportConfig,
-    MarkdownStripProcessor,
+    SessionManager,
     attach_runtime_feedback,
     create_session,
-    default_pronunciation_processors,
     export_debug_bundle,
     wait_for_shutdown_signal,
 )
-from easycat.cancel import CancelToken
-from easycat.integrations.agents.base import AgentRecorder, CancellationMode
-from easycat.llm_output_processing import LLMOutputProcessor
-from easycat.session.actions import EndCallAction, SessionActions

-if TYPE_CHECKING:
-    from openai import AsyncOpenAI
-
-MODEL = "gpt-5.6-luna"
 RUNS_DIR = Path(__file__).parent / "runs"


@@ -68,170 +52,83 @@
     )


-def pronunciation_command(path: Path) -> str:
-    """List the exact text that was handed to the TTS."""
+def debugger_command(path: Path, *, port: int = 8765) -> str:
+    """The command that opens this recording in the browser debugger."""
     return shlex.join(
         [
             "uv",
             "run",
             "easycat",
-            "journal",
-            "grep",
+            "debugger",
+            "serve",
             str(_display_path(path)),
-            "--query",
-            "tts_payload_prepared",
-            "--json",
+            "--port",
+            str(port),
         ]
     )


-def build_output_processors() -> list[LLMOutputProcessor]:
-    """Turn text written for a screen into text written for a voice."""
-    return [
-        MarkdownStripProcessor(),
-        *default_pronunciation_processors(
-            name_pronunciations={"easycat": "ee zee cat"},
-            phone_ellipsis_count=1,
+def build_session():
+    """Build a fresh session. A server calls this once per call and never reuses one."""
+    from agents import Agent  # type: ignore[import-untyped]
+
+    config = EasyConfig(
+        agent=Agent(
+            name="assistant",
+            instructions="You are a helpful voice assistant. Keep replies brief.",
         ),
-    ]
-
-
-class MyWorkflow:
-    """An agent with no framework: a message list and the OpenAI chat API."""
-
-    def __init__(self, client: AsyncOpenAI, actions: SessionActions) -> None:
-        self._client = client
-        self._actions = actions
-        self._history: list[dict] = [
-            {
-                "role": "system",
-                "content": (
-                    "You are a helpful voice assistant. Your words are read aloud, so write "
-                    "plain sentences without lists or links. Keep replies under two sentences."
-                ),
-            }
-        ]
-
-    async def on_user_turn(
-        self,
-        text: str,
-        *,
-        recorder: AgentRecorder,  # naming this parameter selects deep mode
-        cancel_token: CancelToken | None,
-    ) -> AsyncIterator[str]:
-        self._history.append({"role": "user", "content": text})
-
-        # A keyword check keeps the example short. A real agent would use a tool call.
-        if any(w in text.lower() for w in ("bye", "hang up", "goodbye")):
-            # This only queues the request. EasyCat hangs up after the farewell has been
-            # spoken. no_interrupt=True: talking over the farewell does not cancel it.
-            self._actions.enqueue(
-                EndCallAction(reason="user requested hang-up", no_interrupt=True)
-            )
-            reply = "Sure, ending the call. Goodbye."
-            self._history.append({"role": "assistant", "content": reply})
-            yield reply
-            return
-
-        stream = await self._client.chat.completions.create(
-            model=MODEL,
-            reasoning_effort="none",
-            messages=self._history,
-            stream=True,
-        )
-        full = ""
-        try:
-            async with stream as response_stream:
-                async for chunk in response_stream:
-                    if cancel_token is not None and cancel_token.is_cancelled:
-                        break
-                    delta = chunk.choices[0].delta.content or ""
-                    if not delta:
-                        continue
-                    full += delta
-                    yield delta
-        finally:
-            # This also runs when EasyCat closes the generator after a barge-in. Store what
-            # was written; apply_interruption then cuts it back to what was heard.
-            if full:
-                self._history.append({"role": "assistant", "content": full})
-
-    def apply_interruption(self, delivered_text: str, mode: CancellationMode) -> None:
-        """EasyCat calls this after a barge-in with the text the caller heard."""
-        suffix = "..." if delivered_text and mode is CancellationMode.IMMEDIATE_STOP else ""
-        self.replace_last_assistant_text(f"{delivered_text}{suffix}")
-
-    def replace_last_assistant_text(self, text: str) -> None:
-        """Change the last reply, unless the caller has spoken since."""
-        for message in reversed(self._history):
-            if message["role"] == "assistant":
-                message["content"] = text
-                return
-            if message["role"] == "user":
-                # Nothing was written for this turn. Leave the previous reply alone.
-                return
-
-    def snapshot_state(self) -> dict[str, object]:
-        """Choose what a debug bundle may contain about this agent: counts, no words."""
-        last_assistant = next(
-            (
-                str(message["content"])
-                for message in reversed(self._history)
-                if message["role"] == "assistant"
-            ),
-            "",
-        )
-        return {
-            "message_count": len(self._history),
-            "history_roles": [str(message["role"]) for message in self._history],
-            "last_assistant_chars": len(last_assistant),
-            "session_action_pending": self._actions.has_pending,
-        }
+        transport=LocalTransportConfig(),
+        stt="openai-realtime",
+        tts="openai",
+        debug="light",  # "full" writes the journal to disk, so it survives a crash
+    )
+    return create_session(config)


 async def main() -> None:
-    from openai import AsyncOpenAI
-
     if not os.getenv("OPENAI_API_KEY"):
         raise SystemExit("Set OPENAI_API_KEY.")

-    # This script created the client, so this script closes it, after the session.
-    async with AsyncOpenAI() as client:
-        actions = SessionActions()  # the workflow adds requests, the session runs them
-        workflow = MyWorkflow(client, actions)
+    # A server has one manager and many connections. Here there is one microphone, so
+    # there is one key.
+    manager: SessionManager[str] = SessionManager()
+    session = build_session()
+    attach_runtime_feedback(session)

-        config = EasyConfig(
-            agent=workflow,  # EasyCat finds on_user_turn and wraps it in a bridge
-            transport=LocalTransportConfig(),
-            stt="openai-realtime",
-            tts="openai",
-            on_agent_failure="Sorry, I lost my train of thought. Could you say that again?",
-            output_processors=build_output_processors(),
-            session_actions=actions,
-            debug="light",
-        )
-        session = create_session(config)
-        attach_runtime_feedback(session)
+    session_key = f"local-{int(time.time())}"
+    async with manager.connection(session_key, session):
+        print(f"Session {session_key!r} started via SessionManager.")
+        print("Talk. Ctrl-C to stop.\n")
+        try:
+            await wait_for_shutdown_signal(session)
+        except (KeyboardInterrupt, asyncio.CancelledError):
+            pass
+    # Leaving the block stopped the session and freed its key.
+    print("Session stopped; manager released the slot.")

-        try:
-            async with session:
-                print("Talk to your custom agent. Say 'goodbye' to have it hang up.\n")
-                await wait_for_shutdown_signal(session)
-        finally:
-            # The session has stopped by now, but its journal can still be read.
-            RUNS_DIR.mkdir(exist_ok=True)
-            path = RUNS_DIR / f"ch14-bridge-{int(time.time())}.bundle"
-            try:
-                export_debug_bundle(session, path, overwrite=True)
-                print(f"Wrote bundle → {_display_path(path)}")
-                human_command, json_command = measurement_commands(path)
-                print("Measure it with:")
-                print(f"  {human_command}")
-                print(f"  {json_command}")
-                print("See the exact text the TTS was given with:")
-                print(f"  {pronunciation_command(path)}")
-            except Exception as exc:  # noqa: BLE001 — teaching script
-                print(f"(no bundle written: {exc})")
+    # The live resources are closed, but the journal stays readable.
+    assert session.journal is not None
+    records = session.journal.read()
+    counts: dict[str, int] = {}
+    for rec in records:
+        if rec.kind is not JournalRecordKind.EVENT:
+            continue
+        counts[rec.name] = counts.get(rec.name, 0) + 1
+    print("\nPost-stop event counts (top 5):")
+    for name, n in sorted(counts.items(), key=lambda kv: -kv[1])[:5]:
+        print(f"  {n:>4}  {name}")
+
+    RUNS_DIR.mkdir(exist_ok=True)
+    bundle_path = RUNS_DIR / f"ch15-{session_key}.bundle"
+    export_debug_bundle(session, bundle_path, overwrite=True)
+    print(f"\nWrote bundle → {_display_path(bundle_path)}")
+    human_command, json_command = measurement_commands(bundle_path)
+    print("Measure it with:")
+    print(f"  {human_command}")
+    print(f"  {json_command}")
+
+    print("\nOpen the debugger UI on this bundle:")
+    print(f"  {debugger_command(bundle_path)}")


 if __name__ == "__main__":
```

</details>
<!-- END auto:diff -->
