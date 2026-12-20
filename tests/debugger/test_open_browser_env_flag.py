"""``EASYCAT_DEBUGGER_OPEN_BROWSER`` must follow the shared boolean-flag policy.

``easycat._env.is_truthy`` is documented as the single source of truth for
boolean env flags: ``"0"``/``"false"``/``"no"``/``"off"`` are falsy everywhere,
case- and whitespace-insensitively. Both debugger launchers
(``easycat.debugger._autolaunch`` for ``debug="full"`` and
``easycat.debugger.dev`` for ``EASYCAT_DEV``) instead compare the raw string
with ``!= "0"``, so ``EASYCAT_DEBUGGER_OPEN_BROWSER=false`` (or ``no``/``off``,
or ``"0 "`` with a stray space) still pops a browser tab. This is the opt-out
sibling of gh 1382 (tracked in gh 1418), where ``EASYCAT_DEBUGGER_DISABLE`` bypassed ``is_truthy``.
"""

from __future__ import annotations

import sys
import types

import pytest

_FALSY_SPELLINGS = ["false", "no", "off", "FALSE", "0 "]
_XFAIL_REASON = (
    "EASYCAT_DEBUGGER_OPEN_BROWSER is parsed with != '0' instead of easycat._env.is_truthy"
)


def _capture_autolaunch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Arm the ``debug="full"`` launcher and capture ``serve_session`` kwargs."""
    calls: list[dict[str, object]] = []

    def _fake_serve(session: object, **kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setitem(sys.modules, "aiohttp", types.ModuleType("aiohttp"))
    monkeypatch.setattr("easycat.debugger.serve_session", _fake_serve, raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("EASYCAT_DEBUGGER_DISABLE", raising=False)
    monkeypatch.setenv("EASYCAT_DEBUGGER_AUTOLAUNCH", "1")
    monkeypatch.setattr("easycat.debugger._autolaunch._interactive_context", lambda: True)
    return calls


def _capture_dev_launch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Capture ``serve_dev_registry`` kwargs from the ``EASYCAT_DEV`` launcher."""
    calls: list[dict[str, object]] = []

    def _fake_serve_dev_registry(registry: object, **kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setitem(sys.modules, "aiohttp", types.ModuleType("aiohttp"))
    monkeypatch.setattr("easycat.debugger.server.serve_dev_registry", _fake_serve_dev_registry)
    return calls


def _autolaunch_open_browser(monkeypatch: pytest.MonkeyPatch) -> object:
    from easycat.debugger._autolaunch import maybe_launch_debugger_ui

    calls = _capture_autolaunch(monkeypatch)
    maybe_launch_debugger_ui(session=object())  # type: ignore[arg-type]
    assert len(calls) == 1
    return calls[0]["open_browser"]


def _dev_open_browser(monkeypatch: pytest.MonkeyPatch) -> object:
    from easycat.debugger.dev import _launch_dev_ui

    calls = _capture_dev_launch(monkeypatch)
    _launch_dev_ui(port=8765)
    assert len(calls) == 1
    return calls[0]["open_browser"]


# ── Controls: the behaviour that already works ───────────────────


def test_autolaunch_opens_browser_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_DEBUGGER_OPEN_BROWSER", raising=False)
    assert _autolaunch_open_browser(monkeypatch) is True


def test_autolaunch_zero_suppresses_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_DEBUGGER_OPEN_BROWSER", "0")
    assert _autolaunch_open_browser(monkeypatch) is False


def test_dev_launch_opens_browser_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_DEBUGGER_OPEN_BROWSER", raising=False)
    assert _dev_open_browser(monkeypatch) is True


def test_dev_launch_zero_suppresses_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_DEBUGGER_OPEN_BROWSER", "0")
    assert _dev_open_browser(monkeypatch) is False


# ── Bug: other falsy spellings still open a browser ──────────────


@pytest.mark.xfail(reason=_XFAIL_REASON, strict=True)
@pytest.mark.parametrize("value", _FALSY_SPELLINGS)
def test_autolaunch_falsy_open_browser_flag_suppresses_browser(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    from easycat._env import is_truthy

    assert not is_truthy(value)
    monkeypatch.setenv("EASYCAT_DEBUGGER_OPEN_BROWSER", value)
    assert _autolaunch_open_browser(monkeypatch) is False


@pytest.mark.xfail(reason=_XFAIL_REASON, strict=True)
@pytest.mark.parametrize("value", _FALSY_SPELLINGS)
def test_dev_launch_falsy_open_browser_flag_suppresses_browser(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    from easycat._env import is_truthy

    assert not is_truthy(value)
    monkeypatch.setenv("EASYCAT_DEBUGGER_OPEN_BROWSER", value)
    assert _dev_open_browser(monkeypatch) is False
