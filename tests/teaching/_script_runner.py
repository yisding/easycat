"""Run teaching scripts without paying for a fresh interpreter each time.

Teaching tests mostly execute a Python file, capture its text output, and
assert on the resulting JSON.  Starting a subprocess for every such probe is
unnecessary: ``run()`` preserves the familiar ``subprocess.run`` result while
executing those simple calls through ``runpy``.  Commands that test a real CLI
boundary, request a timeout, or use unsupported subprocess options still go
through the standard library unchanged.
"""

from __future__ import annotations

import asyncio
import io
import os
import runpy
import subprocess as _subprocess
import sys
import traceback
from collections.abc import Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from importlib.machinery import ExtensionFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, TypeAlias, cast

CompletedProcess = _subprocess.CompletedProcess

_CommandPart: TypeAlias = str | os.PathLike[str]


def _is_simple_python_script(
    command: Sequence[_CommandPart],
    *,
    capture_output: bool,
    text: bool,
    timeout: float | None,
    extra_options: Mapping[str, Any],
) -> bool:
    return (
        len(command) >= 2
        and os.fspath(command[0]) == sys.executable
        and Path(command[1]).suffix == ".py"
        and capture_output
        and text
        and timeout is None
        and not extra_options
    )


def _system_exit_code(exc: SystemExit, stderr: io.StringIO) -> int:
    if exc.code is None:
        return 0
    if isinstance(exc.code, int):
        return exc.code
    print(exc.code, file=stderr)
    return 1


def _native_packages(names: Iterable[str]) -> set[str]:
    """Return the top-level packages among ``names`` that loaded compiled code.

    Compiled modules register state with the whole process, so importing one a
    second time is not a fresh start: NumPy refuses, and soxr aborts Python if the
    garbage collector has not yet freed the first copy.
    """
    return {
        name.partition(".")[0]
        for name in names
        if isinstance(
            getattr(getattr(sys.modules.get(name), "__spec__", None), "loader", None),
            ExtensionFileLoader,
        )
    }


def _is_package(module: object) -> bool:
    return isinstance(module, ModuleType) and "__path__" in vars(module)


@contextmanager
def _modules_restored() -> Iterator[None]:
    """Unload what the script imports, and bring back what it replaced.

    Scripts install fakes of optional packages such as ``openai``, and a later test must not
    find them. Packages with compiled code are real, and must stay loaded.
    """
    before = sys.modules.copy()
    names = {name: set(vars(module)) for name, module in before.items() if _is_package(module)}
    try:
        yield
    finally:
        added = sys.modules.keys() - before.keys()
        keep = _native_packages(added)
        for name in added:
            if name.partition(".")[0] not in keep:
                sys.modules.pop(name, None)
        sys.modules.update(before)
        # A package also remembers its modules, and what it took from them, as attributes.
        for name, known in names.items():
            if name.partition(".")[0] not in keep:
                for attribute in vars(before[name]).keys() - known:
                    delattr(before[name], attribute)


def _execute_script(
    command: list[str],
    *,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    old_argv = sys.argv[:]
    old_cwd = Path.cwd()
    old_environ = os.environ.copy()
    old_path = sys.path[:]

    workdir = Path(cwd).resolve() if cwd is not None else old_cwd
    script = Path(command[1])
    if not script.is_absolute():
        script = workdir / script
    script = script.resolve()

    try:
        if env is not None:
            os.environ.clear()
            os.environ.update(env)
        os.chdir(workdir)
        sys.argv = [str(script), *command[2:]]
        sys.path.insert(0, str(script.parent))
        with _modules_restored(), redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                runpy.run_path(str(script), run_name="__main__")
            except SystemExit as exc:
                returncode = _system_exit_code(exc, stderr)
            except BaseException:  # noqa: BLE001 intentional boundary or best-effort cleanup
                traceback.print_exc(file=stderr)
                returncode = 1
            else:
                returncode = 0
    finally:
        sys.argv = old_argv
        os.chdir(old_cwd)
        os.environ.clear()
        os.environ.update(old_environ)
        sys.path[:] = old_path

    return returncode, stdout.getvalue(), stderr.getvalue()


def _run_script_with_compatible_event_loop(
    command: list[str],
    *,
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
) -> tuple[int, str, str]:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        running_loop = False
    else:
        running_loop = True

    if not running_loop:
        return _execute_script(command, cwd=cwd, env=env)

    # Probe scripts commonly call asyncio.run(). When the pytest test itself
    # is async, give the script a thread with no already-running event loop.
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(_execute_script, command, cwd=cwd, env=env).result()


def run(
    args: Sequence[_CommandPart],
    *,
    cwd: str | os.PathLike[str] | None = None,
    check: bool = False,
    capture_output: bool = False,
    text: bool = False,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    **kwargs: Any,
) -> CompletedProcess[str]:
    """Execute simple Python probes in-process and delegate other commands."""
    if not _is_simple_python_script(
        args,
        capture_output=capture_output,
        text=text,
        timeout=timeout,
        extra_options=kwargs,
    ):
        return cast(
            CompletedProcess[str],
            _subprocess.run(
                args,
                cwd=cwd,
                check=check,
                capture_output=capture_output,
                text=text,
                env=env,
                timeout=timeout,
                **kwargs,
            ),
        )

    command = [os.fspath(part) for part in args]
    returncode, stdout, stderr = _run_script_with_compatible_event_loop(
        command,
        cwd=cwd,
        env=env,
    )
    completed = CompletedProcess(command, returncode, stdout, stderr)
    if check and returncode:
        raise _subprocess.CalledProcessError(
            returncode,
            command,
            output=stdout,
            stderr=stderr,
        )
    return completed
