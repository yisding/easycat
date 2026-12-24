# Repository Guidelines

For coding work, this file is the primary repository guide.

New to the codebase? Read the
[developer textbook](docs/development/) for the guided architecture, runtime,
testing, decision, and change-recipe tour before making a cross-cutting change.

## Project Structure & Module Organization
- `src/easycat/`: core library code.
- Key subpackages: `session/`, `stages/`, `stt/`, `tts/`, `vad/`, `transports/`, `telephony/`, `integrations/agents/`, `runtime/`, `server/`, `debug/`, `debugger/`, `cli/`.
- Core orchestrators/utilities live alongside: `config/`, `events.py`, `turn_manager.py`, `smart_turn/`, `timeouts.py`.
- Provider interfaces are centralized in `providers.py`; STT/TTS factory registries live in `stt/factory.py` and `tts/factory.py`.
- Agent framework bridges live in `src/easycat/integrations/agents/` (`OpenAIAgentsBridge`, `PydanticAIBridge`, `GenericWorkflowBridge`, `RemoteResponsesAPIBridge`, `LlamaAgentsBridge`, `LangChainBridge`, `LangGraphBridge`, plus `AgentRunner`).
- `src/easycat/models/`: runtime model assets (for example ONNX smart-turn model).
- `tests/`: pytest suite mirroring domains (`tests/stt/`, `tests/tts/`, `tests/vad/`, `tests/session/`, `tests/stages/`, `tests/transports/`, `tests/websocket/`, `tests/integrations/agents/`, `tests/telephony/`, `tests/runtime/`, `tests/cli/`, `tests/debug/`, `tests/debugger/`).
- `examples/`: runnable reference apps covering local microphone, WebSocket, WebRTC, Twilio, and Cartesia/Deepgram/ElevenLabs provider swaps.

## Build, Test, and Development Commands
Prefer the `just` recipes when available; they shell out through `uv`.
[`CONTRIBUTING.md`](CONTRIBUTING.md#the-development-loop) explains them.

- `uv sync --group dev`: install project + dev tools.
- `uv sync --extra <name> --group dev`: install optional provider/transport extras while keeping dev tools (for example `openai`, `openai-agents`, `webrtc`, `telephony`, `local`, `rnnoise`).
- `just`: list every developer task.
- `just check`: run pre-commit, mypy, and every credential-free test; CI
  additionally runs more Python versions, dependency floors, and build smoke.
- `just test-live`: explicitly run live-provider tests serially; credentials
  may make these tests billable.
- `just test-fast`: run the quick tests.
- `uv run pytest`: run the credential-free local suite; `integration_live`,
  `integration_external`, and `serial` tests are excluded by the default
  `addopts` and require explicit `-m` selection.
- `uv run pytest tests/tts/test_tts_openai.py`: run a focused test file.
- `uv run pytest tests/transports/test_webrtc_config.py tests/transports/test_webrtc_lifecycle_server.py tests/transports/test_webrtc_stats_artifacts.py tests/transports/test_webrtc_outbound_audio.py tests/transports/test_webrtc_auth_browser_playground.py`: run focused WebRTC transport tests.
- `uv run easycat doctor --json`: emit parseable first-run environment checks.
- `uv run easycat doctor --env-file .env --json`: emit the same checks after
  loading project `.env` keys.
- `uv run easycat explain json-schema`: inspect the CLI JSON envelope and
  command-specific fields.
- `uv run easycat bundles show PATH --json`: emit a parseable debug
  bundle/journal summary.
- `uv run easycat bundles export PATH --output DIR --json`: write a redacted
  coding-agent context pack and emit export metadata.
- `uv run easycat replay PATH --json`: replay a bundle or journal and emit a
  parseable replay summary.
- `uv run ruff check .`: lint (imports, style, correctness rules).
- `uv run ruff format .`: apply formatting.
- `uv run easycat doctor`: check API keys, optional extras, and provider
  reachability before running credentialed examples.
- `uv run python examples/ws_server.py`: run a local example.
- `uv run python examples/webrtc_server.py`: run the WebRTC example server.

## Coding Style & Naming Conventions
- Python `>=3.11`; match existing typing-first style.
- Prefer async-first code paths and typed protocols/interfaces for provider boundaries.
- Use 4-space indentation and keep lines within Ruff’s configured limit (`99`).
- Naming: modules/functions `snake_case`, classes `PascalCase`, constants `UPPER_SNAKE_CASE`.
- Keep provider implementations focused (one provider per file) and prefer small, composable modules.
- When adding built-in STT/TTS providers, add the config dataclass to the
  matching typing union and add one `ProviderSpec` to the central catalog;
  do not edit derived provider maps directly.
- Let Ruff manage import ordering and common style rules; run it before opening a PR.

## Testing Guidelines
- Framework: `pytest` with `pytest-asyncio` (`asyncio_mode = auto`).
- In the workspace sandbox, async tests that call `asyncio.to_thread` can pass
  their assertions and then hang during pytest teardown in
  `asyncio.Runner.close()` while the default executor shuts down. When that
  exact stack appears with an idle executor worker, rerun the focused suite
  with the prescribed isolated `uv run` command outside the sandbox
  (escalated) before treating it as a product failure.
- Test files use `test_*.py`; test functions use `test_*`.
- Put tests near related domain folders (audio, session, turns, transports, providers, agents, websocket, telephony, VAD, CLI, debugger).
- For live API tests, use `@pytest.mark.integration_live`, pair it with provider
  and surface markers, and skip when credentials are missing. Run them
  explicitly with `just test-live` or `uv run pytest -m integration_live`;
  ordinary pytest runs exclude them even when credentials are present.
- For tests that need external local binaries, SDKs, or services without live
  provider API credentials, use `@pytest.mark.integration_external`.
- No fixed coverage gate is enforced; add or update tests for every behavior change.

## Commit & Pull Request Guidelines
- Recent history shows short, imperative subjects (for example: `add smart turn`, `fix test cases`). Keep that style, but be specific.
- Recommended format: `<scope>: <imperative summary>` (example: `stt: normalize partial transcript events`).
- PRs should include: problem statement, change summary, and test evidence (`uv run pytest` / targeted runs).
- If behavior changes user-visible flows (examples/transports/telephony), include a brief usage note or sample output.

## Security & Configuration Tips
- Use environment variables for secrets (`OPENAI_API_KEY`, `DEEPGRAM_API_KEY`, `ELEVENLABS_API_KEY`); never commit keys.
- Example apps may also require deployment/runtime env vars such as `TWILIO_STREAM_URL`, `TURN_SERVER_URL`, `TURN_USERNAME`, and `TURN_CREDENTIAL`.
- Keep optional provider dependencies in extras and document any new env vars in `README.md`.

## Session Lifecycle Notes
- `await session.stop()` is the single public teardown verb: `force=False` (default) drains in-flight work gracefully, while `force=True` cancels it first. `async with session:` is the preferred scoped idiom and calls `stop(force=True)` on exit.
- Backend teardown (SQLite/Litestream/libSQL/artifact stores), the journal clean-close marker, and the preserved read-only postmortem view are handled internally by `stop()`.
- After a clean `stop()`, postmortem inspection is still valid: `session.journal.read()` and `session.export_debug_bundle(...)` continue to work through the preserved read-only view.
