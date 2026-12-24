# Contributing to EasyCat

Thanks for improving EasyCat. This guide focuses on **testing** —
how to run each test slice, what the markers mean, and how to keep the suite
green. New maintainers should first follow the
[`developer textbook`](docs/development/) for the guided architecture and
source tour. For compact architecture and repository rules, see
[`CLAUDE.md`](CLAUDE.md) and [`AGENTS.md`](AGENTS.md).

## Quick start

```bash
uv sync --group dev        # install project + dev tools
just                       # list every task (or read the justfile)
just check                 # pre-commit + mypy + credential-free tests
```

After adding or editing an `EASYCAT_Exxx` code in
[`src/easycat/errors.py`](src/easycat/errors.py), regenerate the error-code
reference with `uv run python scripts/regen_error_codes.py` (`tests/docs`
checks it).
For local audio or provider work, set the relevant environment variables and
run `uv run easycat doctor` before debugging tests or examples. Use
`uv run easycat doctor --env-file .env` when those keys live in a project
`.env`; add `--json` (`uv run easycat doctor --json`,
`uv run easycat doctor --env-file .env --json`) for parseable
environment/check rows.

Don't have [`just`](https://github.com/casey/just)? Copy the commands from the
[`justfile`](justfile), which has one short recipe per task, or install it with
`uv tool install rust-just`, `brew install just`, `cargo install just`, or your
distro's package manager.

## The development loop

| Task | Command |
| --- | --- |
| Install dev deps | `uv sync --group dev` |
| Install an extra | `uv sync --group dev --extra openai` |
| Everything a PR needs | `just check` |
| Every credential-free test | `just test` |
| Quick tests | `just test-fast` |
| One file or node id | `just test-one tests/core/test_cancel_token.py` |
| Tests that open localhost sockets | `just test-socket` |
| Provider, bridge and transport contracts | `just test-contracts` |
| Load tests | `uv run pytest -m stress` |
| Real provider APIs (can cost money) | `just test-live` |
| Tests that fork | `just test-serial` |
| Line coverage of the quick tests | `just coverage` |
| Lint, formatting check and import contracts | `just lint` |
| Format and auto-fix | `just fmt` |
| Types | `just typecheck` |
| Documentation site | `just docs` |

CI runs the same recipes. It also covers more Python versions, the lowest
supported dependency versions, and the built distributions.

`just check` cannot fully cover the scaffold templates: this checkout's dev venv
installs no agent-framework SDK, so a generated project's SDK-bound wiring test
always skips locally. `.github/workflows/ci.yml`'s
`generated-app-smoke` job is the automated proof — it runs on every push and
pull request, building the wheel, installing `easycat[openai-agents]` from it
into a throwaway venv outside the workspace, and running the generated
project's tests there with the SDK present and outbound provider traffic
blocked. Reproduce that job locally with
`uv run pytest tests/cli/e2e/test_generated_project_wheel.py -m integration_external`
— it needs `uv` and network access to build the wheel and resolve the SDK
extra, is marked `integration_external`, and is excluded from `just test`
and `just check`.

The socket tests for the browser and phone servers, and the tests for the FastAPI
phone examples, skip until you install their extras. Install the ones CI uses
before `just test-socket` when you change those areas:

```bash
uv sync --group dev --extra webrtc --extra telephony --extra telnyx --extra telephony-fastapi
```

If local tests emit dependency warnings right after a lockfile or Dependabot
merge, refresh the virtualenv against the lock before debugging test behavior:

```bash
uv sync --frozen --group dev
```

`uv sync` removes optional-extra packages that are no longer part of the
selected environment. Add the extras you are actively working on, for example
`uv sync --frozen --group dev --extra openai`.

## Parallel runs and xdist safety

`just test` uses `pytest -n auto --dist loadscope` because it includes the
socket suite; `loadscope` keeps every test in a module on the same worker.
`just test-fast` and `just coverage` exclude socket and timing-sensitive tests and
use `--dist load`, allowing xdist to balance
individual tests from large modules. The repository caps `-n auto` at eight
workers by default; set `PYTEST_XDIST_AUTO_NUM_WORKERS` to override it.

Tests marked `serial` call process primitives such as `os.fork()` that are
unsafe after xdist has started worker-management threads. Bare pytest and the
parallel command in `just test` exclude them; `just test` then runs that small
slice without xdist and with both watchdog threads (faulthandler and
pytest-timeout) disabled. Direct-fork tests must instead bound their child
with `signal.alarm`, `select`, or an equivalent primitive. Quick and coverage
runs omit them; CI and nightly run them serially.

If you add tests that bind a **fixed** port (rather than port `0`), keep them
in one module and mark them `integration_socket` — `just test-socket` runs
without xdist.
Bare `uv run pytest` also excludes the `serial` slice as well as live and
external integrations. This keeps the default run from forking pytest's helper
threads and prevents credentials in a developer's shell from turning a local
run into billable provider traffic. Run provider/external lanes explicitly
with `just test-live` / `uv run pytest -m integration_live` or
`uv run pytest -m integration_external`.
Always run coverage as `pytest --cov` — never
`coverage run -m pytest -n auto`, which reports 0% under xdist.

## Marker taxonomy

Markers are **strict** (`strict_markers = true`): an unknown marker fails
collection. The full list lives in `pyproject.toml` under
`[tool.pytest.ini_options].markers`. What they mean:

- `integration_local` — local integration tests with no live services; may use
  fake providers, subprocesses, or filesystem state.
- `integration_socket` — needs localhost socket bind/connect (auto-skipped
  where the sandbox forbids binding; see `tests/conftest.py`).
- `integration_live` — needs live provider/API endpoints, API keys, and
  optional provider extras. Excluded from bare `pytest`, `just test`, and
  `just check`; run explicitly and serially with `just test-live` or
  `uv run pytest -m integration_live`. These tests may incur provider charges.
- `integration_external` — needs external local binaries, SDKs, or services
  without live provider API credentials. Excluded from bare `pytest`,
  `just test`, and `just check`; run explicitly with
  `pytest -m integration_external`.
- `serial` — must run outside xdist (currently direct-`os.fork()` process
  lifecycle coverage). `just test` and CI run this slice separately.
- `slow` — long end-to-end tests; opt in with `-m slow`.
- `contract` — provider / protocol / bridge contract tests.
- `latency` — latency measurement or SLO tests.
- `stress` — load / soak / high-volume tests.
- `allow_task_leak` — explicit escape hatch for async tests that intentionally
  leave background tasks alive beyond the test body.
- `provider_openai` / `provider_deepgram` / `provider_elevenlabs` /
  `provider_cartesia` — provider coverage; `provider("name")` is the generic
  form for custom providers.
- `surface_stt` / `surface_tts` / `surface_agent` / `surface_transport` /
  `surface_vad` — which provider surface is exercised.
- `agent_bridge` — agent bridge contract or live coverage.

There is no marker for "needs an optional extra": tests that need one use
`pytest.importorskip`, and the nightly extras install matrix re-runs the
offline contract tests with each extra's real SDK installed.

Give a provider-scoped test marked `contract`, `integration_live`, or `latency`
both a provider marker and a surface marker. The nightly live jobs select tests
by those markers, so a live test without them runs only in `just test-live`.
Use `integration_external`, not `integration_live`, for local binaries, SDKs,
and services that do not call live provider APIs.

## Cassettes (`tests/cassettes/`)

Provider protocol tests replay **hand-maintained JSON cassettes** so they run
offline and deterministically. There are three transport flavors:

- `tests/cassettes/http/` — request/response pairs (e.g. `openai-stt.json`).
- `tests/cassettes/ws/` — ordered WebSocket frames
  (e.g. `openai-realtime-stt.json`).
- `tests/cassettes/sse/` — server-sent-event streams
  (e.g. `remote-responses-api.json`).

Replay tests live in `tests/contracts/test_*_cassette_replay.py` and assert the
frame schema and ordering. Cassettes are **redacted** — secrets and volatile
fields are stripped (`tests/contracts/test_http_cassette_redaction.py` guards
this). When a provider's wire protocol changes:

1. Capture the new exchange against the live API in a throwaway script.
2. Redact credentials, account ids, and timestamps.
3. Update the JSON cassette and the expected frame order in the replay test.
4. Run `just test-one tests/contracts/`.

Never commit a cassette containing a real key — codespell and the redaction
test are backstops, not a substitute for review.

## RunBundle golden tests (`src/easycat/debug/testing.py`)

A `RunBundle` is a zipped, replayable recording of a full session journal.
`session.export_debug_bundle(path)` writes one; `load_bundle(path)` reads it.
The helpers in `easycat.debug.testing` turn a captured production failure into
a regression test in the same PR that fixes it:

```python
from easycat.debug.testing import load_bundle, assert_turn_completed, assert_no_error


def test_roundtrip_regression():
    bundle = load_bundle("tests/fixtures/roundtrip.zip")
    assert_turn_completed(bundle, turn_id="t1")
    assert_no_error(bundle, turn_id="t1")
```

Available helpers: `load_bundle`; assertion helpers `assert_exact_match`,
`assert_regex`, `assert_turn_completed`, `assert_no_error`, `assert_tool_called`;
and iteration helpers `iter_records`, `turn_records`, `find_record`. To refresh
a golden bundle, re-export it from a session run and re-run the test; review the
bundle diff like any other fixture change.

The same module also covers live text turns and evals (see the
[testing and evals ladder](docs/testing-and-evals.md)):
`run_text_turn` drives one real agent-bridge turn through `send_text` with
Noop audio stages and returns a `TurnResult` — a `RecordSource` the
assertion helpers above accept directly; `run_text_turns` runs a whole
scenario against one session and returns one `TurnResult` per input;
`run_scripted_audio_turn` drives one turn through the real audio pipeline
with scripted stub I/O (no microphone, key or network — it checks pipeline
wiring, not speech quality); `assert_latency` budgets turn
latency with the same percentile code as `easycat latency`; `assert_llm_judge` (with
`extract_transcript` and the default `JUDGE_RUBRIC`) scores conversational
quality, taking `judge=` for offline CI.

## Adding an STT or TTS provider

EasyCat uses **registries**, not inheritance. To add a provider:

1. **Implement** one provider per file under `src/easycat/stt/` or
   `src/easycat/tts/`, satisfying the `STTProvider` / `TTSProvider` Protocol
   in `src/easycat/providers.py`. Reuse `STTBase` / `TTSBase` plumbing.
2. **Add a config dataclass** for the provider's options, then add it to the
   built-in `STTConfig` or `TTSConfig` typing union in the matching factory.
   The union is for static typing; runtime extension dispatch remains catalog-based.
3. **Register** one `ProviderSpec` containing the provider/config pair plus catalog
   metadata (credential env var, install extra, API domains — the
   `ProviderCatalog` rejects incomplete entries at import):
   - STT: `_CATALOG` in `src/easycat/stt/factory.py`.
   - TTS: `_CATALOG` in `src/easycat/tts/factory.py`.

   Do not edit `_PROVIDER_TO_CONFIG`, `_PROVIDERS`, or the metadata maps
   directly; they are derived catalog views kept for compatibility.

   `easycat doctor`, `easycat init` scaffolding, and redaction's sensitive-URL policy all derive from the
   catalog, so they pick the new provider up automatically.
4. **Declare the contract row** in
   `tests/contracts/provider_surface_matrix.py` (a `ProviderSurfaceContract`
   with adapter path, protocol, required extra, credential env var, and
   cassette status) — or add an explicit exclusion with a reason. The matrix
   tests fail if a registered provider has no row. Review the
   [provider contract map](tests/contracts/README.md) before changing provider
   adapters, protocol cassettes, or bridge event grammar.
5. **Add an extra** in `pyproject.toml` `[project.optional-dependencies]` if
   the provider needs an SDK, and wire it into `all` / `quickstart` as
   appropriate.
6. **Tests**: contract tests under `tests/contracts/` plus unit tests under
   `tests/stt/` or `tests/tts/`. Mark provider/surface pairs correctly (see
   the marker list above). If the protocol is replayable, add a cassette. Run
   `just test-contracts`.

## What's expected on a PR

- `just check` is green. It covers the core local source gates: all pre-commit
  hooks, whole-package mypy, and the credential-free local test suite. CI still
  adds version matrices, dependency floors, and builds.
- New code is typed (Python `>=3.11`, typing-first). `mypy` is the
  authoritative type checker: `just typecheck` gates the whole package at
  zero errors (vendored `vad/_funasr_runtime` excluded), with stricter
  checks layered on the core packages (`easycat.debug`, `easycat.runtime`,
  `easycat.stages`, `easycat.session`, and `easycat.integrations`).
- **Patch coverage**: cover the lines your PR changes (`just coverage` locally).
  There is no hard global coverage gate; reviewers look at the diff.
- Tests added/updated for every behavior change.
- Commit subjects follow `<scope>: <imperative summary>`
  (e.g. `stt: normalize partial transcript events`).
- Secrets stay in environment variables; never commit keys or un-redacted
  cassettes.

## Preparing a release

`pyproject.toml` is the package-version source of truth. Before creating a
release candidate:

1. Move completed entries from `Unreleased` into a versioned section in
   [CHANGELOG.md](CHANGELOG.md), and set the same version in `pyproject.toml`.
2. Regenerate and verify the lock with `uv lock` and `uv lock --check`.
3. Run `just check`.
4. Before the first production publish, reserve the `easycat` project name and
   configure pending Trusted Publishers on PyPI and TestPyPI. Manually dispatch
   `.github/workflows/release-validation.yml` until it is green. It builds
   both distributions, installs the wheel into a clean environment, and runs
   the tests and the live OpenAI checks against that installation. Then rehearse
   an RC such as `0.1.0rc1` against TestPyPI. Do not use the production index as
   the first workflow test.
5. Create an annotated tag whose name is exactly `v` plus the project version
   (for example, version `0.1.0rc1` uses tag `v0.1.0rc1`). The release
   validation workflow rejects a mismatched tag before building.

The tag-triggered workflow publishes through OIDC and the reviewer-gated
`pypi` environment. It must not be changed to use a long-lived upload token.
