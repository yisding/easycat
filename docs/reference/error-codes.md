# Error codes

Many errors of EasyCat start with a code such as `EASYCAT_E304`. This page says what each code
means, what causes it, and what to do. The terminal says the same:

```bash
uv run easycat explain EASYCAT_E304
uv run easycat explain
```

A word in brackets stands for the value that your error message shows.

`scripts/regen_error_codes.py` writes this page from
[`src/easycat/errors.py`](../../src/easycat/errors.py). Change the text there, and run it again.

## E1xx — Scaffolding

`easycat init`, templates, and config JSON.

### EASYCAT_E101

**Target <target> already exists and would be clobbered by scaffolding.**

- **Cause:** `easycat init` refuses to write into an existing non-empty directory, regular file, or symlink to avoid clobbering work in progress.
- **Fix:** Choose a new name, or remove the target first (`rm -rf <target>`). For non-empty directories only, `--force` will write into the existing directory without removing its files.
- **Example:** `easycat init my-agent --force`
- **Related:** [EASYCAT_E102](#easycat_e102)

### EASYCAT_E102

**Invalid --config JSON: <problem>**

- **Cause:** The --config payload is not valid JSON, is missing `schema_version`, or contains an unknown key. The init schema rejects unknown keys on purpose so coding agents (Claude Code, Cursor, Codex) get loud feedback on typos.
- **Fix:** Run `easycat explain init-schema` for the full schema. If the problem is an unknown key, check for typos — a fuzzy suggestion is usually printed alongside this error.
- **Example:** `easycat init demo --config '{"schema_version": 1, "template": "openai-agents"}'`
- **Related:** [EASYCAT_E101](#easycat_e101)

### EASYCAT_E103

**Unknown template <template>. Available: <available>**

- **Cause:** The requested template is not in the shipped template catalog.
- **Fix:** Run `easycat init --list-templates` to see the full list. Check spelling — the CLI accepts hyphenated names only (e.g., `openai-agents`, not `openai_agents`).
- **Example:** `easycat init demo --template openai-agents`
- **Related:** [EASYCAT_E102](#easycat_e102)

### EASYCAT_E104

**Unknown provider <provider>. Available: <available>.<hint>**

- **Cause:** No speech provider has this name. Built-in and registered names are listed above.
- **Fix:** Check the spelling. Names are lowercase, with hyphens: `deepgram`, `openai-realtime`.
- **Example:** `stt="deepgram/flux"`
- **Related:** [EASYCAT_E203](#easycat_e203)

### EASYCAT_E105

**Invalid application configuration: <problem>**

- **Cause:** A setting of the bot, or of the place where it runs, is missing or has a value that does not work.
- **Fix:** Change the setting that the message names. `print(app.check(...))` checks a VoiceApp without running it.
- **Example:** `VoiceApp(my_agent).run()`
- **Related:** [EASYCAT_E104](#easycat_e104), [EASYCAT_E203](#easycat_e203)

## E2xx — Environment

`easycat doctor` checks: credentials, extras, reachability.

### EASYCAT_E201

**Python <found> detected — EasyCat requires Python >= 3.11.**

- **Cause:** EasyCat uses typing features and asyncio semantics that only landed in Python 3.11 (PEP 654 ExceptionGroup, PEP 678 exception notes, TaskGroup).
- **Fix:** Install Python 3.11 or newer. With uv: `uv python install 3.12`. From the EasyCat repo, use `uv sync --python 3.12 --group dev`.
- **Example:** `uv python install 3.12  # repo: uv sync --python 3.12 --group dev`

### EASYCAT_E202

**Missing required extra: <extra>**

- **Cause:** The agent or template needs a Python package that is in one of EasyCat's optional extras, but that extra is not installed.
- **Fix:** Install the extra: `uv add 'easycat[<extra>]'`. From the EasyCat repo, use `uv sync --extra <extra> --group dev`.
- **Example:** `uv add 'easycat[openai-agents]'  # or: uv sync --extra openai-agents --group dev`
- **Related:** [EASYCAT_E203](#easycat_e203)

### EASYCAT_E203

**Missing API key: <var>**

- **Cause:** The provider you selected needs an API key in an environment variable. The variable is not set, or it still has a value from an example, such as `sk-your-key-here`.
- **Fix:** Set it: `export <var>=...`, or put it in `.env`. `easycat serve` and `easycat doctor` read that file. For your own script, use `uv run --env-file .env python bot.py`.
- **Example:** `export OPENAI_API_KEY=sk-...`
- **Related:** [EASYCAT_E202](#easycat_e202)

### EASYCAT_E204

**Provider <provider> unreachable: <detail>**

- **Cause:** `easycat doctor` sent an unauthenticated HEAD probe to the provider's API endpoint and received no response. This only checks network/DNS liveness; it does not validate the configured credential.
- **Fix:** Check internet connectivity and DNS, then re-run. If the host still cannot be reached, check the provider's status page. Validate credentials with an explicitly selected live/provider workflow.
- **Example:** `easycat doctor --provider openai`
- **Related:** [EASYCAT_E203](#easycat_e203)

### EASYCAT_E205

**onnxruntime is not importable (smart-turn extra requested).**

- **Cause:** Smart Turn endpoint detection needs `onnxruntime`, which ships in the `smart-turn` extra but is not currently installed in this environment.
- **Fix:** Install Smart Turn support: `uv add 'easycat[smart-turn]'`. From the EasyCat repo, use `uv sync --extra smart-turn --group dev`.
- **Example:** `uv add 'easycat[smart-turn]'  # or: uv sync --extra smart-turn --group dev`
- **Related:** [EASYCAT_E202](#easycat_e202)

### EASYCAT_E206

**No default microphone device detected.**

- **Cause:** `easycat doctor` queried `sounddevice` for the default input device and none was present. On macOS this usually means the terminal application has not been granted microphone access.
- **Fix:** On macOS: System Settings → Privacy & Security → Microphone, grant access to your terminal. On Linux: check PulseAudio or PipeWire is running. On Windows: check Sound settings.

### EASYCAT_E207

**Journal directory is not writable: <path>**

- **Cause:** With `debug="full"`, EasyCat writes a journal of each session to `.easycat/journals/`. It cannot make that folder or write to it, or the disk does not support the WAL mode of SQLite.
- **Fix:** Let this user write there: `chmod u+w .easycat/journals`. Or set `EASYCAT_DATA_DIR` to another folder.

### EASYCAT_E208

**Low disk space at <path>: <free_mb>MB free (need >= 500MB).**

- **Cause:** Journals and bundles can grow to tens of megabytes per session; a machine running low on disk will silently fail to persist recordings.
- **Fix:** Free up disk space or point EasyCat at a larger filesystem with EASYCAT_DATA_DIR.
- **Related:** [EASYCAT_E207](#easycat_e207)

### EASYCAT_E209

**PortAudio runtime library is unavailable.**

- **Cause:** The `sounddevice` Python package is installed, but it could not load the native PortAudio library required by local microphone and speaker I/O.
- **Fix:** Install PortAudio first (Debian/Ubuntu: `sudo apt-get install libportaudio2`; macOS: `brew install portaudio`), then retry.
- **Related:** [EASYCAT_E202](#easycat_e202), [EASYCAT_E206](#easycat_e206)

### EASYCAT_E210

**Not set, or still an example: <var>**

- **Cause:** `required_env` in the `[tool.easycat]` table of `pyproject.toml` says that the bot cannot start without this environment variable. It is not set, or it still has the value from `.env.example`.
- **Fix:** Copy `.env.example` to `.env` if there is no `.env` yet, and write the real value in it. `easycat serve` and `easycat doctor` read that file.
- **Example:** `cp .env.example .env`
- **Related:** [EASYCAT_E203](#easycat_e203), [EASYCAT_E202](#easycat_e202)

## E3xx — Runtime

Session execution: providers, transports, turns.

### EASYCAT_E301

**STT provider <provider> timed out after <timeout>s.**

- **Cause:** The speech-to-text provider did not produce a transcript within the configured `stt_timeout`. The provider may be slow, unreachable, or the audio stream may have stalled.
- **Fix:** Increase `TimeoutConfig.stt_timeout` if the provider is simply slow, or check network connectivity to the STT provider. Inspect the session journal Error record (tagged with this code) for the failing turn.
- **Example:** `TimeoutConfig(stt_timeout=20.0)`
- **Related:** [EASYCAT_E204](#easycat_e204)

### EASYCAT_E302

**Agent timed out after <timeout>s.**

- **Cause:** The agent did not return a response within the configured `agent_timeout`. A tool call, model call, or downstream service is likely hanging.
- **Fix:** Increase `TimeoutConfig.agent_timeout` for long-running agents (and `AgentRunnerConfig.timeout`, if you set one), or add per-tool timeouts inside the agent. Inspect the session journal Error record (tagged with this code) for the turn that stalled.
- **Example:** `TimeoutConfig(agent_timeout=60.0)`
- **Related:** [EASYCAT_E301](#easycat_e301), [EASYCAT_E303](#easycat_e303)

### EASYCAT_E303

**TTS provider <provider> timed out after <timeout>s.**

- **Cause:** The text-to-speech provider did not produce its first audio frame within the configured `tts_first_byte_timeout`. The provider may be slow, unreachable, or rejected the request.
- **Fix:** Increase `TimeoutConfig.tts_first_byte_timeout` if the provider is slow to start, or check network connectivity to the TTS provider. Inspect the session journal Error record (tagged with this code).
- **Example:** `TimeoutConfig(tts_first_byte_timeout=8.0)`
- **Related:** [EASYCAT_E302](#easycat_e302)

### EASYCAT_E304

**Provider <provider> became unreachable mid-call: <detail>**

- **Cause:** A live provider connection dropped during an active session (network blip, server-side disconnect, or the provider closed the stream). Unlike `easycat doctor` probes, this happens while audio is flowing.
- **Fix:** EasyCat will attempt to reconnect automatically; persistent failures surface as EASYCAT_E305. Check network stability and the provider's status page. The session journal Error record carries this code for correlation.
- **Related:** [EASYCAT_E204](#easycat_e204), [EASYCAT_E305](#easycat_e305)

### EASYCAT_E305

**Provider <provider> exhausted <reason> after <attempts> attempt(s).**

- **Cause:** EasyCat either exhausted the failed-attempt retry limit or the successful reconnect-cycle budget for a dropped provider connection. The session can no longer reach the provider.
- **Fix:** Check sustained network connectivity and the provider's status page, then start a new session.
- **Related:** [EASYCAT_E304](#easycat_e304)

## E4xx — Bundle and journal

Debug bundles and journals.

### EASYCAT_E401

**Failed to write debug bundle to <path>: <detail>**

- **Cause:** Serializing the session run bundle to disk failed — usually a read-only path, a full disk, or a permissions problem.
- **Fix:** Verify the target directory is writable and has free space (see EASYCAT_E207 / EASYCAT_E208), then re-export the bundle.
- **Example:** `session.export_debug_bundle('/tmp/run.zip')`
- **Related:** [EASYCAT_E207](#easycat_e207), [EASYCAT_E208](#easycat_e208), [EASYCAT_E402](#easycat_e402)

### EASYCAT_E402

**Failed to load debug bundle from <path>: <detail>**

- **Cause:** The bundle could not be read or parsed — the file is missing, truncated, not a valid EasyCat bundle, or was produced by an incompatible schema version.
- **Fix:** Confirm the path points at a complete bundle produced by a compatible EasyCat version. Re-export from the source session if the file is corrupt.
- **Example:** `load_bundle('/tmp/run.zip')`
- **Related:** [EASYCAT_E401](#easycat_e401)

### EASYCAT_E404

**Not an EasyCat journal: <path>**

- **Cause:** The file is not a SQLite database, or it is one without a `journal` table. A session makes that table right after the file, so `easycat tail` waits a few seconds for it.
- **Fix:** Point at a `.sqlite` journal written by a session with `debug="full"` (by default under `.easycat/journals/`); `debug="light"` keeps its journal in memory. Use `easycat show PATH` for a `.zip` bundle.
- **Example:** `easycat tail .easycat/journals/session-abc123.sqlite`
- **Related:** [EASYCAT_E207](#easycat_e207), [EASYCAT_E402](#easycat_e402)

## E5xx — CLI usage

Command invocation and argument problems.

### EASYCAT_E501

**Nothing to explain about <code>.<hint>**

- **Cause:** It is not an error code of EasyCat, and not a topic of `easycat explain`.
- **Fix:** Run `easycat explain` to see every code and topic.
- **Example:** `easycat explain E203`
