# CLI reference and discovery

This page is the maintained map of EasyCat's command families. Commands use the
installed CLI form; from this repository, prefix them with `uv run` (for
example, `uv run easycat doctor`). Run any command with `--help` for its full
option reference.

## First run and scaffolding

```bash
easycat console                    # offline text console
easycat console --voice-demo       # scripted, keyless audio-pipeline proof
easycat console --live             # explicit provider-backed console
easycat init my-agent              # scaffold a project
easycat init my-agent --easycat-git URL --easycat-git-rev REV # portable dependency
easycat init --list-templates # compare templates, base package requirements, env vars, files, preflight/check/fix/json-schema/run commands
easycat init --list-templates --json # emit the machine-readable template catalog
easycat doctor           # check API keys, optional extras, provider reachability
easycat doctor --json    # emit machine-readable environment checks
easycat doctor --env-file .env
easycat doctor --env-file .env --json # emit checks with project .env loaded
easycat doctor --fix               # explicitly create repairable local state
```

`init --list-templates` reports each scaffold's base `easycat[...]` package
requirement and extras, required environment variables, optional environment
knobs, generated files, and copyable
create/preflight/check/fix/json-schema/run commands. Use its JSON form for
automation.

By default, a CLI running from an editable EasyCat checkout records that local
path in the generated `[tool.uv.sources]`. Use `--easycat-git URL` with optional
`--easycat-git-rev REV` when the project must install in CI or on another
developer's machine. It is mutually exclusive with `--easycat-source PATH`.
JSON config uses `easycat_git`, `easycat_git_rev`, and `easycat_source` with the
same rules; Git credentials belong in a credential helper or SSH agent.

`doctor` distinguishes required, optional, unused, and not-applicable
requirements. Network liveness is not credential validation. The default run
does not create journal directories; `--fix` owns repair mutations.

In a project that `easycat init` scaffolded, `doctor` also checks the environment
variables listed in the `[tool.easycat.scaffold]` table of its `pyproject.toml`.
The JSON report names them under `selection`. `--provider NAME` narrows the
credential and network checks to one provider.

Name a bot file to check that bot instead: `easycat doctor bot.py twilio` lists
the parts it would use on the phone, and every key, extra and setting that it
lacks there. It takes the same `TARGET` and `WHERE` as `easycat serve`, and it
reports what `serve` would stop at. Doctor imports the file, but never runs the
bot. Without a file, your application is not imported.

Every JSON check row carries a `probe` class so the boundary between static
reading and live probing is machine-readable: `static` (declared metadata,
environment variables, module availability), `import`, `filesystem`,
`hardware`, and `network` (one bounded two-second unauthenticated request per
configured provider). The envelope's `probes` object reports which classes
actually ran.

### From a failed doctor to a first run

```bash
easycat init my-agent && cd my-agent   # 1. scaffold the project
uv sync                                # 2. install it
uv run easycat doctor --json           # 3. fails: EASYCAT_E203, no credential
cp .env.example .env                   # 4. fill in the real key, then save
uv run easycat doctor --env-file .env  # 5. green
uv run --env-file .env python agent.py # 6. talk to it
```

When a row fails, its `fix` field says what to do, and `easycat explain CODE`
says more. A missing optional extra shows up when the bot starts, as
`EASYCAT_E202` with the extra to install. A scaffolded project pins its `easycat`
dependency in `[tool.uv.sources]` (EasyCat is unpublished), so add the extra to
the `easycat[...]` list in `pyproject.toml` and run `uv sync`; `uv add` would drop
the pin.

## Running an application

```bash
easycat serve bot.py               # the VoiceApp named app in bot.py, in the browser
easycat serve bot.py local         # the same app on this computer's microphone
easycat serve bot.py text          # and as a chat in the terminal, without audio
easycat serve bot.py twilio --port 8000 # and on the phone; also telnyx
easycat serve my_package.bots:support websocket --host 0.0.0.0 --port 8765
```

`serve` imports the file or module you name, finds the `VoiceApp` in it (called
`app` unless you add `:name`), and calls `app.run(...)` for the place you choose:
`browser` (the default), `local`, `text`, `websocket`, `webtransport`, `twilio`,
or `telnyx`. Keep the file's own `app.run(...)` under `if __name__ == "__main__":`,
so that importing it starts nothing.

Everything else comes from the same environment variables `app.run(...)` reads:
`EASYCAT_SERVE_TOKEN` when a browser, WebSocket or WebTransport server listens
beyond loopback, `EASYCAT_WEBTRANSPORT_CERT` and `EASYCAT_WEBTRANSPORT_KEY` for
the TLS files WebTransport needs, and the `TWILIO_*` or `TELNYX_*` settings for
phone calls. For a phone server, `--port` is the public webhook port.

## Error lookup

```bash
easycat explain E102     # look up errors and CLI schema topics
easycat explain json-schema # document the --json envelope and command metadata
easycat explain --list
```

`explain json-schema` defines the shared JSON envelope and command-specific
fields. The documentation site is <https://yisding.github.io/easycat/>.

## Bundles, journals, replay, and debugging

```bash
easycat bundles list      # list captured debug bundles and crash dumps
easycat bundles list --json # emit machine-readable bundle list
easycat bundles show PATH # summarise a debug bundle or SQLite journal
easycat bundles show PATH --json # emit machine-readable bundle/journal summary
easycat bundles export PATH # write a redacted coding-agent context pack
easycat bundles export PATH --output DIR --json # emit context-pack metadata
easycat inspect PATH      # summarise a debug bundle or SQLite journal
easycat inspect PATH --json # emit machine-readable bundle/journal summary
easycat replay PATH       # read a recording back in order; runs nothing
easycat replay PATH --json # emit machine-readable replay summary
easycat latency PATH
easycat latency PATH --json
easycat diff PATH_A PATH_B
easycat diff PATH_A PATH_B --json
easycat journal grep PATH --query TEXT
easycat journal follow PATH
easycat journal promote PATH TURN_ID --out FILE
easycat tail PATH
easycat debugger serve PATH --no-open-browser
```

Use `bundles list` to discover files instead of guessing paths. `show` and
`inspect` accept a debug bundle or SQLite journal. `export` writes a redacted
coding-agent context pack. Journal search/follow output is redacted. `replay`
reads the records back in order and counts them; it runs no provider, model, or
tool. `journal promote` saves one turn as its own bundle and prints a test that
checks that recording, not a fresh run of your agent. See [observability](observability.md)
for lifecycle, retention, privacy, and storage-budget guidance.

## JSON contract

Commands that support `--json` return the standard envelope described by:

```bash
easycat explain json-schema
```

The command families include template catalogs, scaffold output,
doctor environment/check rows, bundle
list/show/export, inspection, and replay. Command-specific success fields
include `catalog`, `command_note`, `base_requirement`, `create_command`, `repo_create_command`,
`next_step_commands`, `pyproject_name`, `run_command`, `check_command`,
`fix_command`, `easycat_source`, `easycat_git`, `easycat_git_rev`, `environment`,
`checks`, `source_path`, and `frames`. Errors add fields such as
`path` and `output_path` where relevant.

Replace uppercase or angle-bracket placeholders such as `PATH`, `DIR`,
`TURN_ID`, and `<session_id>` before executing copied commands.
