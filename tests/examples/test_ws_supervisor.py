"""The bot whose calls a supervisor can watch: ``examples/ws_supervisor_server.py``."""

from __future__ import annotations

from pathlib import Path

from examples import ws_supervisor_server

EXAMPLES = Path(ws_supervisor_server.__file__).parent


def test_the_server_listens_on_this_computer_only() -> None:
    assert ws_supervisor_server.HOST == "127.0.0.1"


def test_client_supports_optional_token() -> None:
    html = (EXAMPLES / "ws_supervisor_client.html").read_text(encoding="utf-8")

    assert 'id="supervisorToken"' in html
    assert "auth_required" in html
    assert "subscribe.token = token" in html
