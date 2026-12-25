# Guide for contributors and coding agents

EasyCat is a Python framework for voice bots. A user describes a bot with `VoiceApp(agent, ...)`, and runs it in the
terminal, in a browser, or on a phone number. EasyCat moves the sound through echo cancellation, noise reduction, voice
activity detection (VAD), speech-to-text (STT), the agent, and text-to-speech (TTS).

## Commands

```bash
uv sync --group dev                  # install; add --extra NAME for one that you work on
just                                 # list all tasks
just check                           # what a pull request needs
just test-fast                       # quick tests
just test-one tests/stt/test_stt_openai.py
just lint                            # ruff, formatting, import rules
just typecheck                       # mypy
uv run easycat doctor --json         # what this machine lacks
uv run easycat demo                  # one turn without keys or a microphone
uv run easycat show PATH --json      # what happened in a recorded call
uv run easycat export PATH --output DIR --json   # the same for a coding agent, without private data
```

Without `just`, copy the commands from the [`justfile`](justfile). `just test-live` calls real providers and can cost money,
so run it only when somebody asked for it. [CONTRIBUTING.md](CONTRIBUTING.md) has the details, and
[docs/cli.md](docs/cli.md) all commands of `easycat`.

## Where things are

| Path | What is in it |
|---|---|
| `src/easycat/app.py` | `VoiceApp`, the start of everything |
| `src/easycat/session/` | one conversation. `_resolve.py` decides what to use, `_build.py` builds it, `_session.py` runs it, `_turn_runner.py` drives a turn. |
| `src/easycat/agents/` | one bridge per agent framework, for the protocol in `base.py` |
| `src/easycat/stt/`, `tts/`, `vad/`, `smart_turn/` | one file per provider |
| `src/easycat/transports/`, `server/`, `telephony/` | ways in and out, servers, phone calls |
| `src/easycat/journal/`, `bundles/`, `debugger/` | writing, reading and showing recordings |
| `src/easycat/providers.py`, `events.py`, `errors.py` | the protocols for providers, the events, the errors with their codes |
| `src/easycat/testing/`, `cli/`, `_internal/` | test helpers for users, the `easycat` command, plumbing |
| `tests/` | the same names as in `src/easycat/` |
| `examples/` | programs to run |
| `docs/` | [Architecture](docs/architecture.md) and the [developer textbook](docs/development/) are for contributors, the rest is for users |
| `plan/` | decisions and open work |

A package imports only from packages below it. `just lint` checks this, and the
[list](docs/architecture.md#the-packages) has the order.

## Code

- Python 3.11 or newer, with types. Four spaces, 99 characters, `ruff` decides the rest.
- All input and output is async.
- A provider implements a protocol from `providers.py`, without a base class. A new STT or TTS provider is one file and one
  `ProviderSpec` in `factory.py`.
- Cancel a turn with its `CancelToken`, not with an exception. Start tasks in the task scope of their owner.
- What a user can import is listed in [docs/reference/voice-app.md](docs/reference/voice-app.md#imports). Names that start
  with `_` are ours, and may change.
- Comments say what is true now and why, in a few lines. No issue numbers, and no history.
- Error messages say what to do next.
- Before you change something that [Architecture](docs/architecture.md#firm-architecture-decisions) calls settled, change
  that list.

## Tests

- pytest, with `asyncio_mode = auto`. Use `scripted_session` and the other stand-ins from
  [`easycat.testing`](docs/testing-and-evals.md).
- Every change of behavior comes with a test. Do not weaken a test to make it pass.
- Tests that call a provider get the marker `integration_live` and the marker of the provider. Tests that need a program or a
  package from outside get `integration_external`. Neither runs by default.
- In a sandbox without threads for `asyncio.to_thread`, a test can pass and then hang while the event loop closes. If all
  that is left is an idle worker thread, run it again outside of the sandbox before you call it a bug.

## Commits and secrets

- Subject: `<scope>: <what it does>`, such as `stt: normalize partial transcript events`.
- Keys come from environment variables or from `.env`. Never commit one. A recording holds what people said, so do not
  commit or attach a real one.
- Document a new environment variable next to the feature that reads it.
