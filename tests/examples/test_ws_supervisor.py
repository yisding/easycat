"""The bot whose calls a supervisor can watch: ``examples/ws_supervisor_server.py``."""

from __future__ import annotations

from pathlib import Path

import pytest

from examples import ws_supervisor_server

EXAMPLES = Path(ws_supervisor_server.__file__).parent


def test_server_defaults_to_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_WS_CALLER_HOST", raising=False)
    monkeypatch.delenv("EASYCAT_WS_SUPERVISOR_HOST", raising=False)

    settings = ws_supervisor_server._load_settings()

    assert settings.caller_host == "127.0.0.1"
    assert settings.supervisor_host == "127.0.0.1"


def test_server_uses_configured_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_WS_CALLER_HOST", "0.0.0.0")
    monkeypatch.setenv("EASYCAT_WS_SUPERVISOR_HOST", "127.0.0.1")

    settings = ws_supervisor_server._load_settings()

    assert settings.caller_host == "0.0.0.0"
    assert settings.supervisor_host == "127.0.0.1"


def test_client_supports_optional_token() -> None:
    html = (EXAMPLES / "ws_supervisor_client.html").read_text(encoding="utf-8")

    assert 'id="supervisorToken"' in html
    assert "auth_required" in html
    assert "subscribe.token = token" in html
