# EasyCat

Slim, batteries-included voice bot framework that runs idiomatic agents and
workflows from OpenAI Agents SDK, PydanticAI, LangChain, LangGraph,
LlamaAgents, Remote Responses API, or your own async workflow.

### Quickstart

Give `VoiceApp` your agent, then say where it runs:

```python
from agents import Agent

from easycat import VoiceApp

app = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))

if __name__ == "__main__":
    app.run()
```

That talks to you through your microphone and speakers. One word runs the same bot
somewhere else:

```python
app.run("text")  # type to it in the terminal, without audio
app.run("browser")  # talk to it from a web page
app.run("websocket")  # connect a client of your own
app.run("twilio")  # answer a phone number, or use "telnyx"
```

Everything else about the bot is a setting of the app:

```python
app = VoiceApp(
    agent,
    greeting="Hi! How can I help?",
    stt="deepgram/nova-3",
    tts="elevenlabs",
    debug="full",
)
```

`print(app.check("browser"))` shows what the bot will use there, and which key, package or
setting is missing. `easycat doctor bot.py browser` does the same from a terminal, and
`easycat serve bot.py browser` runs the bot from there.

To put a conversation into a program of your own, make the session yourself:

```python
async with app.session("text") as chat:
    print(await chat.send_text("Hello!"))
```

A session also talks through a WebSocket route of your FastAPI or Starlette app:

```python
calls = SessionManager()


@web.websocket("/talk")
async def talk(socket: WebSocket) -> None:
    await calls.run(app.session(WebSocketTransport.from_starlette(socket)))
```

[Production servers](docs/deployment/production-servers.md#inside-your-own-fastapi-or-starlette-app)
has the whole program, with its imports and a check of who may connect.

No key yet? These parts need none, on any server. The bot hears one "hello" in each call,
whatever you say, and its answer "Echo: hello" is a moment of silence:

```python
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD

app = VoiceApp(ScriptedAgent, stt=ScriptedSTT, tts=ScriptedTTS, vad=ScriptedVAD)
```

> Unless you choose others, the bot uses OpenAI for speech to text
> (`gpt-realtime-whisper`) and for the voice, with the key in `OPENAI_API_KEY`. That is
> provider traffic, and it may cost money.

## Install

Python 3.11+ is required. On Python 3.15, the `quickstart` extra and the other
onnxruntime-backed extras wait on upstream onnxruntime wheels; see
[docs/install.md](docs/install.md#runtime-notes).

First prove the checkout works without API keys, audio hardware, or provider
traffic:

```bash
uv sync --group dev
uv run easycat --version
uv run easycat console --voice-demo
```

`console --voice-demo` runs one scripted turn through the real audio pipeline
and writes a replayable debug bundle. Ambient API keys are ignored; only
`easycat console --live` opts into provider traffic that may incur charges.

Local microphone/speaker modes also need the PortAudio runtime. Install it
before the Python extra on Linux or macOS:

```bash
# Debian/Ubuntu
sudo apt-get update
sudo apt-get install -y libportaudio2

# macOS
brew install portaudio
```

EasyCat is not published to PyPI yet. For a portable application dependency,
pin a Git commit (replace `<commit-sha>` with the revision you audited):

```toml
[project]
dependencies = ["easycat[quickstart]"]

[tool.uv.sources]
easycat = { git = "https://github.com/yisding/easycat.git", rev = "<commit-sha>" }
```

Use `easycat = { path = "/path/to/easycat", editable = true }` only when
developing EasyCat and the application together. Generated scaffolds make that
editable source explicit when they are created from a local checkout. Generate
a portable scaffold directly with
`uv run easycat init my-agent --easycat-git https://github.com/yisding/easycat.git --easycat-git-rev <commit-sha>`;
Git and local source options are mutually exclusive.

For this repository, the commands below go from the checkout to a talking bot.
The first command preserves an existing `.env`; after it runs, edit `.env` and
add your key before running doctor:

```bash
uv sync --extra quickstart --group dev
test -e .env || cp .env.example .env
uv run easycat doctor --env-file .env
uv run --env-file .env easycat serve examples/voice_app.py local
```

Prefer exported shell variables? `uv run easycat doctor` and
`uv run easycat serve examples/voice_app.py local` work the same once
`OPENAI_API_KEY` is exported. Add `--json` (`uv run easycat doctor --json`, or
`uv run easycat doctor --env-file .env --json`) for parseable checks. See the
[installation and extras guide](docs/install.md) for browser, telephony,
provider, agent-framework, and local-model installs.

## Choose Your Path

| You want to | Start here | First move |
|---|---|---|
| Run a local mic/speaker voice bot | [Install](#install) | `uv sync --extra quickstart --group dev`, then `uv run easycat doctor`; for `.env` keys, use `uv run easycat doctor --env-file .env` and `uv run --env-file .env easycat serve examples/voice_app.py local` |
| No mic or API key yet | [Journal demo](examples/journal_demo.py) and [hardware-free teaching spine](docs/teaching/#hardware-free-checkpoint-spine) | Run `uv run easycat console --voice-demo` or `uv run python examples/journal_demo.py`; use `uv run python docs/teaching/offline_spine.py --run --jobs 4` for one credential-free checkpoint from every chapter |
| Learn EasyCat feature by feature | [EasyCat feature ladder](docs/using-easycat/) | Start with [`VoiceApp`](docs/using-easycat/00-first-voice-app/), then add one product capability per chapter |
| Understand how voice agents work | [One-page overview](docs/teaching/how-voice-agents-work.md), then the [teaching ladder](docs/teaching/) | `uv run python docs/teaching/one_turn.py` shows a real session, with an interruption, and needs no mic or key |
| Choose a runnable example | [Examples matrix](examples/README.md) | Pick a bot for the browser, a phone number or your agent framework |
| Scaffold a new app | [CLI and scaffolds](#cli) | `uv run easycat init --list-templates` before `uv run easycat init my-agent` |
| Contribute or validate a change | [Developer textbook](docs/development/) and [Contributing](CONTRIBUTING.md) | Read the system map, then run `just check` |
| Maintain architecture, package boundaries, or coding-agent context | [Architecture map](CLAUDE.md) and [agent guide](AGENTS.md) | Review provider registries and session lifecycle |
| Operate or debug sessions | [Observability](docs/observability.md) and [Docker deployment](docs/deployment/docker.md) | Run `easycat bundles list`; add `uv sync --extra debugger --group dev` for the UI |

## Learn the pipeline from scratch

Start with [How a voice agent works](docs/teaching/how-voice-agents-work.md), one
page that follows a single question from the caller's mouth to the bot's reply.
The 16-chapter [teaching ladder](docs/teaching/) then builds each part from
scratch, from audio chunks to running many calls at once. Each chapter is a
self-contained folder with a runnable program and exercises. Use this route when
you want to understand the machinery rather than only assemble an application.

## Learn EasyCat feature by feature

The [EasyCat feature ladder](docs/using-easycat/) starts with a working
`VoiceApp`, then adds runtime modes, providers, conversation controls, tools,
agent frameworks, sessions, debugging, evals, servers, telephony, and operations
one capability at a time.

## CLI

These examples use the installed form. From this repository, prefix commands
with `uv run`, for example `uv run easycat doctor`.

```bash
easycat console --voice-demo        # deterministic, keyless proof of life
easycat init --list-templates       # compare application/provider scaffolds
easycat doctor                      # inspect local readiness without changing it
easycat doctor --env-file .env --json
easycat serve bot.py                # run the VoiceApp in bot.py in the browser
easycat bundles list                # discover captured runs and journals
```

`easycat init --list-templates` reports each scaffold's base `easycat[...]`
package requirement and extras, required environment variables, optional
environment knobs, generated files, and copyable
create/preflight/check/fix/json-schema/run commands. Add `--json` for the
machine-readable catalog. A generated default app builds the
same `VoiceApp(...).run("local")` shape as the quickstart, behind an importable
`make_app()` and an `if __name__ == "__main__":` guard.

Use the [CLI reference](docs/cli.md) for every command family and
`easycat explain json-schema` for the stable JSON envelope. Coding agents should start with [AGENTS.md](AGENTS.md) and
[llms.txt](llms.txt).

## Current capabilities

- Session pipeline: noise reduction, echo cancellation, VAD, turn taking, STT,
  agent streaming, output processors, and TTS.
- STT and TTS: OpenAI, Deepgram, ElevenLabs, and Cartesia.
- VAD: Silero, FunASR, and optional TEN VAD. Noise reduction: RNNoise with a
  passthrough fallback.
- Transports: Local, WebSocket, WebRTC, WebTransport, Twilio Media Streams, and
  Telnyx Media Streams.
- Agent/workflow adapters: `OpenAIAgentsBridge`, `PydanticAIBridge`,
  `LangChainBridge`, `LangGraphBridge`, `LlamaAgentsBridge`,
  `RemoteResponsesAPIBridge`, and `GenericWorkflowBridge`.
- Typed events, interruption, Twilio/Telnyx Call Control session actions,
  multi-session servers,
  durable journals, replay, latency analysis, and debugger tooling.

## Build beyond the quickstart

EasyCat does not replace your agent framework. Pass an OpenAI Agents SDK,
PydanticAI, LangChain, LangGraph, LlamaAgents, Remote Responses API, or your own
async workflow object to `VoiceApp`/`EasyConfig`; the matching bridge is selected
automatically. Construct a bridge directly only when you need bridge-specific
options.

The top-level import surface is curated and lazy. See the
[public API contract](docs/public-api.md) before adding or depending on new
`from easycat import ...` names.

Detailed routes:

- [VoiceApp → EasyConfig → Session](docs/from-easyconfig-to-session.md) for
  lifecycle ownership, typed event subscriptions, async turns, and postmortems.
- [Runtime modes](docs/using-easycat/01-runtime-modes/) and the
  [browser playground](docs/browser-playground.md) for local and server modes.
- [Providers and voices](docs/using-easycat/02-providers-and-voices/) and
  [provider authoring](docs/extending/) for hosted, local, and third-party stages.
- [Tools and output processors](docs/using-easycat/04-tools-actions/) and
  [agent bridges](docs/using-easycat/05-agent-bridges/).
- [Telephony](docs/using-easycat/10-telephony/) and
  [production servers](docs/deployment/production-servers.md).
- [Observability](docs/observability.md) and
  [testing and evals](docs/testing-and-evals.md).
- [Runnable examples](examples/README.md) with exact extras, environment
  variables, and commands.

For every page, open [docs/README.md](docs/README.md) or the
[documentation site](https://yisding.github.io/easycat/). Repository architecture lives in
[CLAUDE.md](CLAUDE.md); contribution commands live in
[CONTRIBUTING.md](CONTRIBUTING.md).
