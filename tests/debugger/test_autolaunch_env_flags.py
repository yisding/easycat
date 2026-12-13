"""Boolean env flags read by the ``debug="full"`` debugger auto-launch.

``easycat._env.is_truthy`` is documented as the single source of truth for
boolean env flags: ``"0"``/``"false"``/``"no"``/``"off"`` are falsy everywhere.
The dev-mode launcher (``easycat.debugger.dev``) already routes
``EASYCAT_DEBUGGER_DISABLE`` through it, so ``EASYCAT_DEBUGGER_DISABLE=0`` keeps
the dev UI enabled. The ``debug="full"`` auto-launcher
(``easycat.debugger._autolaunch``) instead tests the raw string, so the same
``EASYCAT_DEBUGGER_DISABLE=0`` silently disables it. Tracked in gh 1382.
"""

from __future__ import annotations

import sys
import types

import pytest


def _arm_interactive_launch(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Opt in, fake an interactive terminal, and capture ``serve_session`` calls.

    ``aiohttp`` is stubbed because the launcher only probes that it imports;
    ``serve_session`` itself is replaced, so no server is started.
    """
    calls: list[object] = []

    def _fake_serve(session: object, **kwargs: object) -> None:
        calls.append(session)

    monkeypatch.setitem(sys.modules, "aiohttp", types.ModuleType("aiohttp"))
    monkeypatch.setattr("easycat.debugger.serve_session", _fake_serve, raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("EASYCAT_DEBUGGER_AUTOLAUNCH", "1")
    monkeypatch.setenv("EASYCAT_DEBUGGER_OPEN_BROWSER", "0")
    monkeypatch.setattr("easycat.debugger._autolaunch._interactive_context", lambda: True)
    return calls


def test_autolaunch_still_launches_when_disable_flag_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control: with the disable flag unset, the armed launcher launches."""
    from easycat.debugger._autolaunch import maybe_launch_debugger_ui

    calls = _arm_interactive_launch(monkeypatch)
    monkeypatch.delenv("EASYCAT_DEBUGGER_DISABLE", raising=False)

    sentinel = object()
    maybe_launch_debugger_ui(session=sentinel)  # type: ignore[arg-type]
    assert calls == [sentinel]


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_truthy_disable_flag_suppresses_autolaunch(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    """Control: a truthy ``EASYCAT_DEBUGGER_DISABLE`` keeps suppressing the launch."""
    from easycat.debugger._autolaunch import maybe_launch_debugger_ui

    calls = _arm_interactive_launch(monkeypatch)
    monkeypatch.setenv("EASYCAT_DEBUGGER_DISABLE", value)

    maybe_launch_debugger_ui(session=object())  # type: ignore[arg-type]
    assert calls == []


@pytest.mark.xfail(
    strict=True,
    reason=(
        "gh 1382: _autolaunch treats any non-empty EASYCAT_DEBUGGER_DISABLE "
        "(including '0'/'false') as set instead of using is_truthy"
    ),
)
@pytest.mark.parametrize("value", ["0", "false", "no", "off"])
def test_falsy_disable_flag_does_not_suppress_autolaunch(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    """A falsy ``EASYCAT_DEBUGGER_DISABLE`` must not disable the debugger."""
    from easycat._env import is_truthy
    from easycat.debugger._autolaunch import maybe_launch_debugger_ui

    assert not is_truthy(value)
    calls = _arm_interactive_launch(monkeypatch)
    monkeypatch.setenv("EASYCAT_DEBUGGER_DISABLE", value)

    sentinel = object()
    maybe_launch_debugger_ui(session=sentinel)  # type: ignore[arg-type]
    assert calls == [sentinel]
