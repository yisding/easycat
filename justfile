# EasyCat developer tasks. Install just: https://github.com/casey/just
# CI runs the same recipes.

# Wide output keeps Rich tables whole: a pytest-xdist worker has no terminal and
# would fall back to 80 columns, which truncates names the CLI tests look for.
export COLUMNS := "200"

# The release workflow sets this to the pytest of an environment that holds the
# built wheel: `just pytest=/path/to/venv/bin/pytest test-fast`.
pytest := "uv run pytest"

fast := "not integration_socket and not integration_live and not integration_external and not contract and not latency and not slow and not stress and not serial"

# List the tasks.
default:
    @just --list

# Run everything a pull request needs: pre-commit hooks, mypy and the credential-free tests.
check: && typecheck test
    uv run pre-commit run --all-files

# Run every credential-free test.
test: && test-serial
    {{ pytest }} -q -n auto --dist loadscope

# Run the quick tests: no sockets, contract suites, or long and timing-sensitive tests.
test-fast *ARGS:
    {{ pytest }} -q -n auto --dist load -m "{{ fast }}" {{ ARGS }}

# Run one test file or node id, for example `just test-one tests/core/test_cancel_token.py`.
test-one TARGET:
    {{ pytest }} "{{ TARGET }}"

# Run the tests that open localhost sockets.
test-socket:
    {{ pytest }} -q -m "integration_socket and not integration_live"

# Run the provider, bridge and transport contract suites.
test-contracts:
    {{ pytest }} -q -m "contract and not integration_live"

# Run the tests that call real provider APIs. This can cost money and needs API keys.
test-live:
    {{ pytest }} -m integration_live

# These tests fork the process, which is not safe inside an xdist worker or while
# the timeout and faulthandler threads are running.
# Run the tests that must not share a process.
test-serial:
    {{ pytest }} -q -o faulthandler_timeout=0 -o timeout=0 -m serial

# Run the quick tests and report line coverage.
coverage: (test-fast "--cov --cov-report=term-missing --cov-report=xml")

# Check lint, formatting and the import contracts.
lint:
    uv run ruff check .
    uv run ruff format --check .
    uv run lint-imports

# Format the code and fix what ruff can fix.
fmt:
    uv run ruff check --fix .
    uv run ruff format .

# Type-check the package.
typecheck:
    uv run mypy src/easycat scripts/smoke_langchain_versions.py

# Run the benchmarks that need no other framework.
perf:
    uv run python perf/bench_endpoint_latency.py
    uv run python perf/bench_journal.py
    uv run --extra smart-turn python perf/bench_smart_turn.py

# Build the documentation site and fail on warnings.
docs:
    uv run --group docs mkdocs build --strict
