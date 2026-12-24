"""Debugger optional-extra install hint coverage."""

from __future__ import annotations

import builtins
import logging
import sys
import types
from typing import Any

import pytest

from easycat.debugger import server as debugger_server
from easycat.debugger.dev import _launch_dev_ui


def _block_aiohttp(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def fail_aiohttp_import(
        name: str,
        globals: dict[str, Any] | None = None,
        locals: dict[str, Any] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> Any:
        if name == "aiohttp":
            raise ImportError("missing aiohttp")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fail_aiohttp_import)


def _allow_aiohttp_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "aiohttp", types.ModuleType("aiohttp"))


def _assert_debugger_hint(message: str) -> None:
    assert "uv add 'easycat[debugger]'" in message
    assert "uv sync --extra debugger --group dev" in message
    assert "pip install easycat[debugger]" not in message


def test_debugger_server_missing_aiohttp_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_aiohttp(monkeypatch)

    with pytest.raises(RuntimeError) as exc_info:
        debugger_server._ensure_aiohttp()

    _assert_debugger_hint(str(exc_info.value))


def test_debugger_app_missing_aiohttp_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    _block_aiohttp(monkeypatch)

    with pytest.raises(RuntimeError) as exc_info:
        debugger_server._make_app(source=object())

    _assert_debugger_hint(str(exc_info.value))


def test_dev_debugger_missing_aiohttp_install_hint(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _block_aiohttp(monkeypatch)

    with caplog.at_level(logging.INFO, logger="easycat.debugger"):
        _launch_dev_ui(port=8765)

    message = "\n".join(record.message for record in caplog.records)
    assert "skipping dev debugger ui" in message.lower()
    _assert_debugger_hint(message)


def test_dev_debugger_logs_warning_when_the_server_raises_oserror(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _allow_aiohttp_import(monkeypatch)

    def fail_serve(*args: Any, **kwargs: Any) -> None:
        raise OSError("port busy")

    monkeypatch.setattr(debugger_server, "serve_dev_registry", fail_serve)

    with caplog.at_level(logging.WARNING, logger="easycat.debugger"):
        _launch_dev_ui(port=8765)

    assert any(
        record.levelno == logging.WARNING
        and "Could not start dev debugger UI on port 8765: port busy" in record.message
        for record in caplog.records
    )


def test_dev_debugger_logs_exception_when_the_server_raises_runtimeerror(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _allow_aiohttp_import(monkeypatch)

    def fail_serve(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("startup exploded")

    monkeypatch.setattr(debugger_server, "serve_dev_registry", fail_serve)

    with caplog.at_level(logging.ERROR, logger="easycat.debugger"):
        _launch_dev_ui(port=8765)

    matching = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and "Dev debugger UI failed to start; continuing without it." in record.message
    ]
    assert len(matching) == 1
    assert matching[0].exc_info is not None
    assert matching[0].exc_info[0] is RuntimeError
