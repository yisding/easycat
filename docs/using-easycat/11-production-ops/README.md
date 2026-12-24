# Chapter 11: Ship and Operate

On Monday you deploy a small fix at 10:15, and support hears from thirty people whose call ended in the
middle of a sentence. On Wednesday all dashboards are green, while callers say that the bot "takes ages".
On Friday the server runs out of memory, restarts, and the only recording of the call you wanted to
study is gone.

Each of these can be decided in advance. This chapter goes through the decisions: what to watch, when
to send callers to a server, how to deploy under live calls, and what survives a crash.

## Prerequisites

- Complete [chapter 7](../07-observability/) for journals, [chapter 9](../09-multi-caller/) for capacity and
  shutdown, and [chapter 10](../10-telephony/) if people phone in.
- If you followed the earlier chapters, you have everything you need. Otherwise run `uv sync --group dev`
  from the repository root.
- You need no key and no server for the scripts.

## A voice service is not a web service

Most hosting advice assumes short requests. A voice call breaks three of its assumptions:

| Web request | Voice call | What follows |
|---|---|---|
| Lasts milliseconds | Lasts minutes | Stopping a process cuts people off |
| Can be retried | Lives in one process's memory | You cannot move a call to another server |
| 500 ms slower is annoying | 500 ms slower feels like a bad listener | A slow machine is already a broken one |

The scratch chapter on [operating in production](../../teaching/15-operate-in-production/) builds these
ideas from the start and follows one incident to its cause.

## What to watch

Server numbers tell you whether the machine is well. Callers notice other things, so watch those
first:

| What the caller says | Watch | EasyCat metric or record |
|---|---|---|
| "It takes ages to answer" | time from the end of the caller's turn to first audio, P50 and P95 | `easycat.turn.latency` |
| "It talks over me" | how long the bot goes on after being interrupted | `easycat.interruption.cutoff_latency` |
| "The sound breaks up" | delays in the event loop, dropped audio | `easycat.event_loop.lag`, `easycat.queue.dropped.total` |
| "It went silent" | errors by provider | `easycat.provider.errors.total` |
| "I couldn't get through" | refused callers | `easycat.server.sessions.rejected.total` |

`easycat.turn.latency` starts when EasyCat decides that the caller has finished. The caller has been
waiting since their last word, around 0.6 seconds longer with the default settings. The scratch
chapter on [latency](../../teaching/12-evals-and-latency/) shows how to measure what they feel.

`VoiceServer` offers its counters as JSON at `/metrics`, with the same token as your callers use. For
histograms such as the latencies, connect OpenTelemetry. Until you install an exporter, those numbers go
nowhere, without a warning. [Observability](../../observability.md) has the full list.

### Metrics are bounded; journals are forensic

A metric answers "how many?" cheaply, for ever. A journal answers "what happened in this call?" and
contains what people said. Keep them apart. Never put a session ID, phone number, transcript or raw
address into a metric label. Each new value creates a new series to store, and private data ends up in
a system that many people can read. EasyCat refuses labels it does not know:

```bash
uv run python docs/using-easycat/11-production-ops/main.py
```

```text
PASS policy: public bind has auth, capacity, and bounded drain windows
PASS health: draining fails readiness and raw metric paths are rejected
PASS durability: clean SQLite journal reopened as a read-only postmortem
```

Alert on what callers feel: P95 latency, refused callers, provider errors, and few calls when you expect
many. One failed call is a line in a journal, and no reason to wake somebody.

## Liveness and readiness answer different questions

`VoiceServer` answers both on port 8080, without a token:

- `/health/live`: **is this process stuck?** If it fails, restart the process, which ends all its calls.
- `/health/ready`: **should the next caller come here?** If it fails, send new callers elsewhere. Calls in
  progress go on.

Mix them up and a busy server gets restarted for being busy. Do not restart because of a provider outage
either. A new process of yours does not repair somebody else's service.

Readiness fails while the server is `draining`, `at_capacity`, or not yet listening
(`route_stack_not_ready`). Started from a manifest with `VoiceServer.from_manifest(...)`, it also checks
that the manifest loaded and that keys and packages are there. With `from_app` those two checks
show as `skipped`, so run `uv run easycat doctor` before you start.

**The first caller.** Models take time to load and connections take time to open. With `warmup=True`, the
default, that happens when a session starts, before the caller has said anything. Turn it off only if
you have measured that it costs you more than it saves.

## Shutdown order is part of correctness

What went wrong on Monday? The deploy stopped the process, and by default that ends every call. Callers
on a WebSocket are cut off in mid-sentence ([chapter 9](../09-multi-caller/)). This recipe lets the
calls finish:

1. **Tell the load balancer first.** Take the server out of rotation, then wait for as long as the balancer
   needs to notice. EasyCat cannot do this for you: when `VoiceServer.stop()` runs, its health address
   closes too, and probes get "connection refused". In Kubernetes, use a `preStop` hook that sleeps.
2. **Stop with patience.** Set `drain_mode="await_natural_end"`. No new callers get in, and the current ones
   talk on until they hang up.
3. **Limit the patience.** `drain_timeout_s` should be near your longest acceptable call, for example 600
   seconds. The default is 30.
4. **Let the outer limit be the longest.** The process manager must wait for the `preStop` sleep, plus
   `drain_timeout_s`, plus `force_shutdown_timeout_s` (10 seconds), and a little more. Kubernetes calls this
   `terminationGracePeriodSeconds`. If it is shorter, the process is killed during step 3.

```python
VoiceServerConfig(
    host="0.0.0.0",
    auth=bearer_auth_from_env("EASYCAT_SERVE_TOKEN"),
    max_sessions=20,
    drain_mode="await_natural_end",
    drain_timeout_s=600,
)
```

A deploy now takes ten minutes per process in the worst case. Start the new processes before you drain
the old ones, or you will be short of room meanwhile.

The phone servers and WebSocket helpers from the last two chapters have no `drain_mode`. When they shut
down, they finish the replies in progress and then end every call. For them, wait in step 1 until the
calls have ended.

## Add servers by counting calls

Processor load is a poor signal. A session spends most of its time waiting, so the load looks low
until the moment when sound begins to break up. Count calls instead: compare
`easycat.server.connections.active` with your `max_sessions`, and start another process well before
they meet, for example at 70 percent. New processes take time to become ready, and calls in progress do
not move over.

Put the server near the speech and model services, then near the callers. Every stage makes at least one
network trip per turn, so a distant region is paid for several times in each answer.

## When a provider fails during a call

| What fails | What the caller notices | What you can do |
|---|---|---|
| The model | silence after their question | `on_agent_failure="Sorry, could you say that again?"` ([chapter 4](../04-tools-actions/)) |
| Speech to text | the bot does not react at all | listen for `Error` events, and say something with `prompt_agent` |
| Text to speech | silence, also instead of your apology | on a phone, let the carrier speak: `twiml_say_and_hangup(...)` |

Decide in advance after how many failures you give up and hand the caller to a person. A caller
forgives "I am having trouble, let me connect you" sooner than ten seconds of nothing.

Also decide when a call is too long. EasyCat ends outbound calls after `max_call_duration_s`. Incoming
calls have no limit, and one that never ends keeps costing money for speech and model. Set a limit at
your carrier, or stop old sessions yourself.

## Durability includes crash recovery and retention

What happened to Friday's recording? By default (`debug="light"`), the journal lives in memory and dies
with the process. With `debug="full"`, it goes to a SQLite file. How much of it survives a sudden death?
`crash.py` starts a second process that writes a record every 10 ms, kills it without warning, and
opens what is left:

```bash
uv run python docs/using-easycat/11-production-ops/crash.py
```

```text
records written before the kill  157
records on disk afterwards       150
lost from the end                about 70 ms
crashed calls set aside          1, in crash-dumps/call-1.sqlite
```

EasyCat collects records and saves them together, at the latest after 100 ms or 100 records, and at
once when a turn starts or ends. So a crash costs you at most the last tenth of a second. When the next
session starts, it moves the journals of crashed calls to `crash-dumps/`, where `easycat inspect` can open
them.

| What dies | `light` | `full` (SQLite) | `full` with a copy elsewhere |
|---|---|---|---|
| The process | everything lost | last 0.1 s lost | last 0.1 s lost |
| The machine, power | everything lost | last seconds lost, if the disk survives | last seconds lost |
| The disk, or a container without a volume | everything lost | everything lost | last seconds lost |

For the last column, use `journal_backend="sqlite+litestream"` or `"libsql"`. Then restore a journal from
the copy once, on purpose. The exact guarantees are in
[the durability notes](../../../src/easycat/runtime/DURABILITY.md).

You can keep the script's own journal and open it, as you would after an incident:

```bash
uv run python docs/using-easycat/11-production-ops/main.py --data-dir .easycat/tutorial/ch11
uv run easycat inspect .easycat/tutorial/ch11/journals/chapter-11-ops-checkpoint.sqlite
uv run easycat inspect .easycat/tutorial/ch11/journals/chapter-11-ops-checkpoint.sqlite --json
```

**These files are recordings of people.** EasyCat keeps at most 50 journals, 2 GiB and 14 days in
`journals/`, whichever is reached first. By default it does not delete the older ones. It packs them into
`archive/`, where they stay until you remove them. `journal_retention="delete"` deletes them instead.
Decide how long you may keep them, who may read them, and how you delete one person's calls when they
ask. In many places you must tell callers that they are recorded. Ask somebody who knows the law where
you operate.

## Validation is a ladder, not one command

Test cheaply first, and pay for realism only when the cheap steps pass:

| Step | Command | Costs |
|---|---|---|
| Your own conversations | the tests from [chapter 8](../08-testing-evals/) | seconds |
| Your machine and keys | `uv run easycat doctor` | seconds |
| EasyCat itself, from this repository | `uv run easycat validate quick --json` | minutes |
| Real providers | `uv run easycat validate live` | keys, money |
| The complete package | `uv run easycat validate release --json` | build tools, more time |
| A real call to the staging server | your ears | five minutes, never skip it |

```bash
uv run easycat validate quick
uv run easycat validate report .easycat/validation/latest.json
uv run easycat validate report .easycat/validation/latest.json --json
```

[Validation](../../validation.md) explains every lane.

### Build once and run the installed artifact

Build one image or package, test it, and deploy exactly that one. If you build again for production, you
deploy something nobody has tested. Give it keys when it starts, never as Docker build arguments,
because those stay readable in the image. The repository has a container to begin with:

```bash
docker compose --env-file docker/.env -f docker/compose.yaml up --build
```

[Docker](../../deployment/docker.md) and [production servers](../../deployment/production-servers.md) go
through hosting in detail.

## Practice failure before production does it for you

On a staging server, make one call and then do one of these. Before each, write down what the caller will
hear and which signal will tell you:

- deploy a new version;
- make the model time out;
- fill the server to `max_sessions` and call again;
- kill the process and find the call's journal;
- pull the caller's network cable;
- point the server at a wrong provider key.

## Treat operations as a contract

Before the first real caller, you should be able to answer yes to each:

- [ ] We deploy the same artifact that we tested, and can go back to the last one.
- [ ] Authentication and a session limit work through the real load balancer.
- [ ] A deploy lets a five-minute call finish. We have tried it.
- [ ] We see P95 latency, refused callers and provider errors, and somebody is told when they are bad.
- [ ] The bot says something when the model fails.
- [ ] A call cannot run for ever.
- [ ] We know what a crash loses, and how long recordings are kept.
- [ ] Callers know that they talk to a bot and whether they are recorded.

## What you should be able to answer now

> Readiness fails because the server is full. Should it be restarted?

No. A restart ends every call. New callers should go to another process.

> We use `await_natural_end`, and calls are still cut off after 30 seconds. Why?

`drain_timeout_s` is still 30, or the process manager's own limit is.

> The process was killed. Is the journal complete?

With `debug="full"`, up to the last tenth of a second. With `light`, there is none.

## Ladder complete

You began with a bot that answered you through a microphone. You can now choose its voice and its
manners, give it tools, control and observe a session, test it, serve many callers, answer a phone, and
keep it running. [The exercises](./EXERCISES.md) turn this chapter into a plan for your own service.

To understand what happens inside, build it yourself in [the scratch ladder](../../teaching/), or read
[how voice agents work](../../teaching/how-voice-agents-work.md).
