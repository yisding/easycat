"""Global pytest configuration for integration test capability gating."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys

import pytest
import pytest_asyncio

from tests._hypothesis_profiles import register_hypothesis_profiles

# Typer bakes FORCE_TERMINAL at import time when GITHUB_ACTIONS / FORCE_COLOR /
# PY_COLORS is set, switching --help to ANSI panel rendering that the CLI help
# assertions (and scaffold smoke subprocesses) don't expect. Pin plain-text
# rendering before typer loads — and re-pin the baked constant if it already
# did. Subprocess-spawned CLI calls inherit the scrubbed environment.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"
for _ci_color_var in ("GITHUB_ACTIONS", "FORCE_COLOR", "PY_COLORS"):
    os.environ.pop(_ci_color_var, None)
if "typer.rich_utils" in sys.modules:
    sys.modules["typer.rich_utils"].FORCE_TERMINAL = False

register_hypothesis_profiles()

_MAX_AUTO_XDIST_WORKERS = 8


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--fail-on-skip",
        action="store_true",
        help="Fail the run when a selected test is skipped. For CI jobs that install "
        "everything their tests need, where a skip means the tests proved nothing.",
    )


def pytest_sessionfinish(session: pytest.Session) -> None:
    if not session.config.getoption("fail_on_skip", default=False):
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None and reporter.stats.get("skipped") and session.exitstatus == 0:
        reporter.write_line("--fail-on-skip: a selected test was skipped", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _can_bind_localhost() -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return True
    except OSError:
        return False


_HAS_LOCALHOST_SOCKET_ACCESS = _can_bind_localhost()


def _xdist_auto_worker_count() -> int:
    """Keep ``-n auto`` useful on large developer and hosted machines."""
    configured = os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS")
    if configured is not None:
        try:
            workers = int(configured)
        except ValueError as exc:
            raise pytest.UsageError(
                "PYTEST_XDIST_AUTO_NUM_WORKERS must be a positive integer"
            ) from exc
        if workers < 1:
            raise pytest.UsageError("PYTEST_XDIST_AUTO_NUM_WORKERS must be a positive integer")
        return workers
    return min(os.cpu_count() or 1, _MAX_AUTO_XDIST_WORKERS)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Cap xdist auto-scaling while preserving its documented environment override."""
    del config
    return _xdist_auto_worker_count()


def _format_task(task: asyncio.Task[object]) -> str:
    coroutine = task.get_coro()
    name = getattr(coroutine, "__qualname__", None) or getattr(coroutine, "__name__", None)
    return f"{task.get_name()} ({name or coroutine!r})"


@pytest.fixture(autouse=True)
def _restore_easycat_logger_state():
    """Restore the ``easycat`` logger after each test.

    ``enable_console_logging`` (reached via ``run()``, ``EasyConfig`` debug
    modes, and the console/serve CLI paths) attaches a handler and flips
    ``propagate = False`` on the ``easycat`` logger. Left in place, that state
    leaks across tests and blinds ``caplog`` (which relies on root-handler
    propagation) for every later test in a serial full-suite run. Snapshot and
    restore handlers, level, and propagate so each test sees pristine state.
    """
    logger = logging.getLogger("easycat")
    handlers = list(logger.handlers)
    level = logger.level
    propagate = logger.propagate
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)
    logger.propagate = propagate


@pytest.fixture
def sdk_only_vad(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register ``acmevad``, a VAD that needs an SDK EasyCat has no extra for."""
    from easycat.providers import VADProvider
    from easycat.stubs import NoopVAD
    from easycat.vad.factory import _CATALOG

    class AcmeVADConfig:
        pass

    spec: dict[str, object] = {
        "providers": (NoopVAD, AcmeVADConfig),
        "extras": None,
        "probe_modules": "acme_vad_sdk",
        "capabilities": frozenset({"endpointing"}),
        "capability_resolvers": None,
        "env_vars": None,
        "api_domains": (),
    }
    assert isinstance(NoopVAD(), VADProvider)
    for table, value in spec.items():
        monkeypatch.setitem(getattr(_CATALOG, table), "acmevad", value)
    monkeypatch.setitem(_CATALOG.config_to_provider, AcmeVADConfig, NoopVAD)


@pytest_asyncio.fixture
async def fail_on_leaked_asyncio_tasks(request: pytest.FixtureRequest):
    """Fail async tests that leave new pending tasks on the pytest event loop."""
    if request.node.get_closest_marker("allow_task_leak") is not None:
        yield
        return

    loop = asyncio.get_running_loop()
    before = set(asyncio.all_tasks(loop))
    yield

    # Let callbacks scheduled by the test and by dependent fixture teardowns run.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    current = asyncio.current_task(loop)
    leaked = [
        task
        for task in asyncio.all_tasks(loop)
        if task not in before and task is not current and not task.done()
    ]
    if not leaked:
        return

    for task in leaked:
        task.cancel()
    await asyncio.gather(*leaked, return_exceptions=True)
    leaked_summary = ", ".join(sorted(_format_task(task) for task in leaked))
    pytest.fail(f"asyncio task leak detected: {leaked_summary}")


@pytest.fixture(autouse=True)
def _enable_async_task_leak_check(request: pytest.FixtureRequest) -> None:
    """Install the async leak check only for tests that actually use an event loop."""
    uses_asyncio = pytest_asyncio.is_async_test(request.node) or any(
        name.endswith("_scoped_runner") for name in request.fixturenames
    )
    if uses_asyncio:
        request.getfixturevalue("fail_on_leaked_asyncio_tasks")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if _HAS_LOCALHOST_SOCKET_ACCESS:
        return

    skip_socket = pytest.mark.skip(
        reason="integration_socket tests require localhost socket access in this environment"
    )
    for item in items:
        if item.get_closest_marker("integration_socket") is not None:
            item.add_marker(skip_socket)
