# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

For coding work, use this file and [AGENTS.md](AGENTS.md) as the repository
guides. The root [llms.txt](llms.txt) file is a short index of the docs.

## Project Overview

EasyCat is a Python voice bot framework that runs idiomatic agents and
workflows from OpenAI Agents SDK, PydanticAI, LangChain, LangGraph,
LlamaAgents, Remote Responses API, or your own async workflow. It handles the
full audio pipeline: echo cancellation → noise reduction → VAD → STT → agent → TTS, with pluggable
providers at each stage.

## Commands

Prefer the `just` recipes when available; each recipe shells out through `uv`.
The raw `uv` commands below are the fallback when `just` is not installed. The
[`CONTRIBUTING.md`](CONTRIBUTING.md#the-development-loop) table lists every task.

```bash
uv sync --group dev              # Install project + dev tools
just                             # List every task
just check                       # Pre-commit + mypy + credential-free tests
just test-live                   # Explicit live-provider tests (may be billable)
just test-one tests/stt/test_stt_openai.py  # Run one test file
just test-fast                   # Quick tests
```

```bash
uv run pytest                    # Credential-free suite (live/external/serial excluded)
uv run pytest tests/stt/test_stt_openai.py              # Run one test file
uv run easycat doctor --json     # Parseable first-run environment checks
uv run easycat doctor --env-file .env --json  # Parseable checks with project .env loaded
uv run easycat explain json-schema  # CLI JSON envelope and field contract
uv run easycat bundles show PATH --json  # Parseable bundle/journal summary
uv run easycat bundles export PATH --output DIR --json  # Redacted context pack metadata
uv run easycat replay PATH --json  # Parseable replay summary
uv run ruff check .              # Lint
uv run ruff format .             # Format
uv run easycat doctor            # Check credentials/extras before examples
uv run python examples/ws_server.py  # Run an example
```

## Architecture

**Pipeline flow:** Transport (audio in) → EchoCanceller → NoiseReducer → VAD → STT → [SmartTurn] → Agent → TTS → Transport (audio out). AEC runs on the raw mic signal *before* NoiseReducer because NR's nonlinear processing breaks AEC convergence. The `EchoCanceller` also consumes transport-accepted bot playback as reference audio (fed in by `session/_audio_router.py`) so it can subtract the bot's own playback from the captured mic signal. The reference is playback accepted at the transport boundary, not raw TTS provider output — feeding generated audio would teach the canceller about sound the listener may never receive.

The full architecture explanation — the `session/` collaborator map
(`session/_components.py`, `session/_wiring.py`, `session/_turn_runner.py`, …),
stage and provider layers, agent bridges, and the dual-backend fallback
chains — lives in [docs/architecture.md](docs/architecture.md). Update that
page when moving modules; this file keeps only the orientation map below.
New maintainers should use the
[developer textbook](docs/development/) for the chapter-by-chapter source,
test, decision, and pitfall tour.

**Package map:**
- `session/` — core orchestrator package: `Session` lifecycle plus per-concern collaborators (`session/_components.py` constructs them, `session/_wiring.py` wires them, `session/_turn_runner.py` drives a turn).
- `app.py` — `VoiceApp`: a frozen description of a bot, and the way in for users. `run`, `serve`, `session`, `check` and `replace`. Read this file first.
- `_launch/` — what `VoiceApp` does when it runs: the words for each place (`places.py`), what is missing (`check.py`), the sessions of a server (`sessions.py`), and signals, banner and terminal (`runner.py`, `terminal.py`).
- `session/_resolve.py` decides every choice an app leaves open, without opening anything, and `session/_build.py` builds the `Session` from it.
- `config/` and `helpers.py` — the old way in (`EasyConfig`, `create_session`), which is about to be removed. Do not use it in new code.
- `events.py` — `EventBus` pub/sub. Two event layers: provider-scoped (`STTEvent`, `TTSEvent`) emitted by providers, mapped to EasyCat-level events (`STTFinal`, `TTSAudio`, `TurnStarted`, etc.) by Session. Catalog: [docs/reference/events.md](docs/reference/events.md).
- `providers.py` — `@runtime_checkable` Protocol definitions for all provider interfaces. Providers use duck typing, not inheritance.
- `session/turn_manager.py` — 5-state turn FSM with pre-roll buffering and interruption detection; `smart_turn/` — optional ONNX endpoint detection.
- `journal/` — the record of what a session did; the journal is the single source of truth for all observability.
- `session/_stages/` — one recorded call per provider; `bundles/` — `RunBundle` serialization; `debugger/` — aiohttp debugger UI; `cli/` — Typer command surface.
- `server/` — one config object per kind of server (`config.py`), the WebSocket/WebRTC/WebTransport servers, and what they share with the phone servers: capacity and draining, auth, health/readiness, and metrics.
- Provider subpackages `stt/`, `tts/`, `vad/`, `transports/`, `telephony/` — one provider per file; `AudioQueueMixin`, `ServerTransportBase`, and `TransportDegraded` are re-exported from `easycat.transports` for out-of-tree transports (see `docs/extending/`); agent bridges in `agents/` behind the `AgentBridge` protocol.
- `session/_turn_context.py` — `TurnContext` per-turn state and the `TurnHandle` protocol.
- `audio/`, `text/` and `_internal/` — audio and reply-text helpers, and plumbing that several packages share.

## Key Patterns

- **Protocol over inheritance** — all providers defined as `typing.Protocol` in `providers.py`
- **Async-first** — all I/O is async; providers are async iterators
- **Cooperative cancellation** — `CancelToken` (not exceptions) for turn/TTS cancellation
- **Describe, then build** — `VoiceApp(...)` holds names, configs, live parts or factories. `app.session(...)` builds a `Session`. `create_stt()`, `create_tts()`, `create_vad()` and `create_noise_reducer()` build one part
- **Provider registries** — `stt/factory.py` and `tts/factory.py` each build a `ProviderCatalog` (`_internal/provider_catalog.py`) from one `ProviderSpec` per backend. Construction, doctor, scaffolding, and redaction all read that spec. To add a built-in provider, write its module and add one spec.
- **Event bus injection** — a provider config that declares optional `event_bus` receives the session bus when unset; no provider requires it. Injected STT/TTS/VAD/noise/AEC/transport instances that emit provider-scoped events expose synchronous `set_event_bus(bus)`; private attribute probes are compatibility-only.
- **Silent stand-ins** (`session/_silent.py`) — `NoopSTT`, `NoopTTS`, `NoopVAD`, `NoopTransport` fill the parts a session was built without; **scripted providers** (`testing/scripted.py`) play one voice turn in tests and demos

## Session Lifecycle

Reader-facing reference: [docs/reference/session-lifecycle.md](docs/reference/session-lifecycle.md).

- `await session.stop()` is the single public teardown verb: `force=False` (default) drains in-flight work gracefully, while `force=True` cancels it first. `async with session:` is the preferred scoped idiom and calls `stop(force=True)` on exit
- Backend teardown (SQLite/artifact stores), the journal clean-close marker, and the preserved read-only postmortem view are handled internally by `stop()`
- After a clean `stop()`, `session.journal.read()` and `session.export_debug_bundle(...)` must still work through the preserved read-only postmortem view

## Style

- Python ≥3.11, typing-first
- 4-space indent, 99-char line limit (ruff)
- Ruff extensions: E, F, I, W, UP, C901, PLR0912, PLR0915, ASYNC, B, RUF006, T201, A001, A003, LOG, PERF203, PERF403, TID251
- Commit format: `<scope>: <imperative summary>` (e.g., `stt: normalize partial transcript events`)

## Testing

- pytest with pytest-asyncio (`asyncio_mode = auto`)
- `@pytest.mark.integration_live` for live API tests (skipped without credentials);
  pair live/contract/latency tests with provider and surface markers
- `@pytest.mark.integration_external` for external local binaries, SDKs, or
  services that do not use live provider API credentials
- Tests mirror source structure: `tests/stt/`, `tests/tts/`, `tests/vad/`, `tests/session/`, `tests/transports/`, `tests/cli/`, `tests/debugger/`, etc.
