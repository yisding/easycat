# Contributing to EasyCat

Thank you for helping. [AGENTS.md](AGENTS.md) has the map and the rules on one page, for people and for coding agents. The
[developer textbook](docs/development/) explains how the code works, chapter by chapter, and
[Architecture](docs/architecture.md) says what is settled.

```bash
uv sync --group dev
just check
```

[`just`](https://github.com/casey/just) runs the commands of the project. Install it with `uv tool install rust-just` or
your package manager, or copy the commands out of the short [`justfile`](justfile).

## The development loop

| Task | Command |
| --- | --- |
| Everything that a pull request needs | `just check` |
| All tests that need no keys | `just test` |
| The quick ones | `just test-fast` |
| One file or one test | `just test-one tests/core/test_cancel_token.py` |
| Servers on localhost | `just test-socket` |
| Contracts of providers, bridges and transports | `just test-contracts` |
| Load | `uv run pytest -m "stress and not integration_live"` |
| Real providers. This can cost money. | `just test-live` |
| Lint, formatting, and which package may import which | `just lint` |
| Format the code | `just fmt` |
| Types | `just typecheck` |
| Coverage of the quick tests | `just coverage` |
| The documentation site | `just docs` |
| Benchmarks, except the comparison with other frameworks | `just perf` |

CI runs the same commands, and also other Python versions, the oldest supported dependencies, and the finished package.

To work on a part that needs an extra, add it to what you have, for example with
`uv sync --inexact --extra browser --extra twilio --extra telnyx` for the servers. Tests for extras that you do not have
are skipped. If you see strange warnings after a merge, run your `uv sync` command again.

Some files are generated. After a change to an error code in [`src/easycat/errors.py`](src/easycat/errors.py), run
`uv run python scripts/regen_error_codes.py`. After a change to a script in `docs/teaching/`, run
`uv run python scripts/regen_teaching_chapters.py`.

## Tests

Tests are in directories named after the packages. An async test needs no decorator. Say what must be true in the name of
the test, and change or add a test with every change of behavior.

Use the stand-ins of [`easycat.testing`](docs/testing-and-evals.md) in place of real providers. If a recorded call shows a
mistake, `easycat promote` cuts out the turn, so that a test can [check it](docs/testing-and-evals.md). The [chapter about
tests](docs/development/08-development-and-testing.md) in the textbook has more.

`uv run pytest --markers` lists the markers. These decide where a test runs:

- `integration_live`: calls a real provider. It needs a key, can cost money, and runs only with `just test-live` and at
  night. The night run chooses tests by provider, so add `provider_openai`, `provider_deepgram`, `provider_elevenlabs` or
  `provider_cartesia`.
- `integration_external`: needs a program or a package that is not in the project, such as the test that installs a finished
  wheel. Run it with `-m integration_external`.
- `integration_socket`: opens a port. Use port 0, or keep tests with a fixed port in one file.
- `serial`: must run alone, because it calls `os.fork()`. These run without the timeout of pytest, so give the child one of
  its own, with `signal.alarm`.
- `slow`, `stress`, `latency`, `contract`: not part of `just test-fast`.

`just test` uses several processes. `PYTEST_XDIST_AUTO_NUM_WORKERS` sets how many.

### Recorded protocols

The tests in `tests/contracts/test_*_cassette_replay.py` play back JSON files from `tests/cassettes/`, so they need no
network. We write these files by hand. When a provider changes its protocol, look at a real exchange with a script that you
throw away, remove keys, account ids and times, and update the file and the order that the test expects. Never commit a key.

## Adding an STT or TTS provider

A provider can live in a package of its own, and [Extending EasyCat](docs/extending/README.md) says how. For one that
belongs into EasyCat:

1. Write one file in `src/easycat/stt/` or `src/easycat/tts/`, with the provider and a config dataclass. The docstring of
   the package says which class to start from. Over HTTP, a voice takes less than 100 lines, as in
   [`tts/openai.py`](src/easycat/tts/openai.py). Use the names that the others use: `api_key`, `model`, `voice`,
   `language`, `base_url`, `sample_rate`.
2. Add one `ProviderSpec` to `_CATALOG` in `factory.py` next to it. `easycat doctor` and `easycat init` read it too. Add
   the domain of its API to `_internal/provider_domains.py`, so that addresses are taken out of recordings.
3. Export both classes in `__init__.py`, once for type checkers and once for the import.
4. If it needs a package, add an extra to `pyproject.toml`, and to `all`.
5. Add it to the contract tests in `tests/contracts/test_stt_provider_contracts.py` or `test_tts_provider_contracts.py`,
   and test what is special about it in `tests/stt/` or `tests/tts/`. The
   [list of contract tests](tests/contracts/README.md) says what is checked where.
6. Name it in [`docs/reference/voice-app.md`](docs/reference/voice-app.md), and in [chapter 2 of the
   tutorial](docs/using-easycat/02-providers-and-voices/README.md) with its options.

If you forget the table, the domain, the export or the contract tests, `just test` fails and says what is missing.

## Adding something else

The textbook has a [recipe](docs/development/10-guided-change-recipes.md) for an event, a journal record, a transport, a
documentation page and more. Each names the files to change and the tests to run.

## A pull request

- `just check` passes.
- New code has types, and tests cover the lines that you changed.
- The documentation is still true.
- The subject of each commit says where and what: `stt: normalize partial transcript events`.
- The description says what was wrong, what you changed, and how you tested it.

## Making a release

`version` in `pyproject.toml` is the version.

1. Give the entries under "Unreleased" in [CHANGELOG.md](CHANGELOG.md) a version, and set the same one in
   `pyproject.toml`.
2. Run `uv lock` and `just check`.
3. Start the workflow "Release Validation" by hand until it passes. It installs the finished package, and runs the tests and
   the live checks of OpenAI against it.
4. Create an annotated tag, `v` and the version: `v0.1.0rc1` for `0.1.0rc1`. This starts the release, and a reviewer has to
   approve it.

Before the first release, upload a release candidate to TestPyPI by hand. Then reserve the name `easycat` on PyPI, and set
up a Trusted Publisher for `release.yml`, so that no password for PyPI has to be stored.
