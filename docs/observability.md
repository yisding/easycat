# Observability

Four things tell you what a bot is doing:

| | Use it to |
|---|---|
| [Recordings](#recordings) | find out exactly what happened in one conversation |
| [Logs](#logs) | see warnings and errors while the program runs |
| [Metrics and traces](#metrics-and-traces) | watch many conversations in production |
| [Events](reference/events.md) | make your app react. They are gone afterwards. |

## Recordings

EasyCat writes down every step of a session in a *journal*: the turns, what was said, the tool calls, how long each step
took, and every error. `debug=` says how much:

| | `"light"` (default) | `"full"` | `"off"` |
|---|---|---|---|
| Where | in memory | in a file, in `.easycat/` | nowhere |
| What | turns, words, tools, times and errors | that, and the sound and every step of the speech providers | nothing |
| After a crash | lost | [kept](#when-the-program-dies) | |

A journal lives in one place. A *debug bundle* is a copy of it in one ZIP file, to keep or to send:

- `VoiceApp(agent, record_to="runs")` writes one for each conversation when it ends.
- `session.export_debug_bundle("call.zip")` writes one when you want, also after `stop()`.

The [command line](cli.md) reads both. Start with `easycat list` and `easycat show PATH --issues`, which puts the worst
problem first: errors, timeouts, slow steps, empty transcripts, and sound that is too quiet or distorted.
`easycat latency PATH` says [where the time went](latency.md).

In Python, `session.journal.read()` returns the records, and [Journal records](reference/journal-records.md) lists them.
To read along while the session runs:

```python
import asyncio

from easycat import VoiceApp


async def watch(app: VoiceApp) -> None:
    async with app.session("local") as session:
        stop = asyncio.Event()

        async def print_records() -> None:
            async for record in session.journal.follow(stop=stop):
                print(record.name, record.data)

        printing = asyncio.create_task(print_records())
        await session.wait_ended()
        stop.set()
        await printing
```

The records of the last moment may be missing there. `session.journal.read()` has them all.

A `"light"` journal keeps the last 10,000 records. `session.journal.dropped_records` counts what had to go, and
`easycat show` tells you too. `journal_capacity` in [`DebugConfig`](reference/voice-app.md#debugconfig) changes the limit.

### The debugger

`easycat debug PATH` opens a recording in the browser: a timeline of each turn, the sound, the words, every record, and
the problems that it found. It needs the extra `easycat[debugger]`.

To watch conversations while they happen, start the bot with `EASYCAT_DEV=1`, or with `app.run("browser", dev=True)`. One
page then shows all sessions of the program, and `debug` is `"full"` unless you set it. The page listens on port 8765 of
this machine only, or on the next free port. `EASYCAT_DEV_DEBUGGER_PORT` chooses one,
`EASYCAT_DEBUGGER_OPEN_BROWSER=0` opens no tab, and `EASYCAT_DEBUGGER_DISABLE=1` turns the page off.

The debugger has no password. Do not let others reach it.

### What a recording gives away

A recording is meant for finding mistakes, so it holds what the caller and the bot said, and with `"full"` also their
voices. EasyCat removes keys and passwords, and nothing else. Treat the files like the calls themselves, and do not attach
them to a public issue.

- `DebugConfig(redaction="pii")` also removes words, prompts, phone numbers, addresses and home paths before they are
  written. You cannot get them back.
- `DebugConfig(capture_audio=False)` keeps the words and no sound.
- `easycat export PATH` makes a folder without private data for a coding agent. `easycat grep` and `easycat tail` hide
  what was said.

### Files and space

`debug="full"` writes to `.easycat`, to the directory in `EASYCAT_DATA_DIR`, or to `DebugConfig(data_dir=...)`:

```text
.easycat/
  journals/<session_id>.sqlite      one journal per session
  artifacts/<session_id>/           its sound and its larger data
  crash-dumps/                      journals of programs that died
  archive/<session_id>.tar.gz       old sessions
```

Only the user who runs the bot can read these files. When a session ends, EasyCat tidies up: it keeps at most 50 journals,
2 GiB, and 14 days, and moves older sessions to `archive/`. With `DebugConfig(retention="delete")` it deletes them instead.
Nothing ever deletes `archive/`, bundles, or copies that you made. That is up to you.

### When the program dies

With `debug="full"`, a crash loses very little. EasyCat saves the journal at the start and at the end of each turn, and in
between at least every 100 ms or 100 records. What was saved survives a Python error, a crash of a native library, and
`kill -9`.

If the whole machine goes down, you can lose the last seconds, because the operating system had not written them to the
disk yet, usually 5 to 30 on Linux. To lose less, [copy the journals to object
storage](deployment/docker.md#copying-journals-to-object-storage-with-litestream) while the bot runs. Use a normal disk
for the directory, not NFS, EFS or tmpfs: there, less is certain, or everything is gone after a restart.

The next session that starts in the same directory moves the journal of the dead one to `crash-dumps/`, with its sound.
`easycat list` shows such a journal as `crashed (uncommitted)` before that and as `crash-dump` after it, and every other
command can read it.

If the journal itself fails, for example because the disk is full, the conversation goes on without it.
`session.journal.degraded` is then true. A conversation that starts while the disk fails is recorded in memory, as with
`debug="light"`, and EasyCat logs an error.

## Logs

`app.run()` prints EasyCat's warnings and errors to the terminal, unless your program has set up logging itself. Everywhere
else, with `app.serve()` or a session that you started, EasyCat prints nothing. Set up logging as usual to see it:

```python
import logging

logging.basicConfig(level=logging.WARNING)
```

All loggers are below `easycat`. These variables change what `app.run()` and `easycat serve` print:

| Variable | Values |
|---|---|
| `EASYCAT_LOG_LEVEL` | `debug`, `info`, `warning` (default), `error`, `critical` |
| `EASYCAT_LOG_FORMAT` | `human` (default), `text` without colors, or `json`, one object per line |
| `EASYCAT_ENV` | `prod` makes `json` the default format |
| `EASYCAT_QUIET` | `1` hides the status lines and the live transcript |
| `EASYCAT_DEBUG` | `1` makes the `easycat` command print the whole traceback of an error |

A JSON line has `ts`, `level`, `logger`, `msg`, `session_id`, `turn_id`, and `exc` when there was an exception. The two ids
say which conversation a line belongs to, and are `-` outside of one.

The logs are for people, and their wording changes. A program should read the journal.

## Metrics and traces

EasyCat reports to [OpenTelemetry](https://opentelemetry.io/) if your program has set it up. Install an SDK and an
exporter, and create the `MeterProvider` and the `TracerProvider` before the first session. `OTEL_SERVICE_NAME`,
`OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_PROTOCOL` configure the exporter. Without an SDK, nothing happens.

For simple counts you need none of that: a server answers
[`GET /metrics`](deployment/production-servers.md#health-and-metrics) with JSON.

| Kind | Names |
|---|---|
| Histogram, in seconds | `easycat.turn.latency`, `easycat.stage.latency`, `easycat.journal.append.latency`, `easycat.event_loop.lag`, `easycat.interruption.cutoff_latency` |
| Counter | `easycat.turns.total`, `easycat.audio.bytes.total`, `easycat.audio.frames.total`, `easycat.provider.errors.total`, `easycat.session.errors.total`, `easycat.transport.disconnects.total`, `easycat.queue.dropped.total`, `easycat.interruption.total` |
| Gauge | `easycat.sessions.active`, `easycat.queue.depth`, `easycat.journal.degraded` |

The browser, WebSocket and phone servers add these:

| Kind | Names |
|---|---|
| Histogram, in seconds | `easycat.server.request.duration` |
| Counter | `easycat.server.requests.total`, `easycat.server.sessions.rejected.total` |
| Gauge | `easycat.server.connections.active`, `easycat.server.draining` |

You can send these anywhere. Every label comes from a fixed list and has few values. Words, tokens, addresses and session
ids are not on it.

EasyCat measures slow turns and does not act on them. Set the alarms in your monitoring, and use `assert_latency` from
[`easycat.testing`](testing-and-evals.md) to fail a build.
