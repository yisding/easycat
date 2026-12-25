"""The web pages that talk to a bot."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_websocket_browser_client_clears_scheduled_audio_on_barge_in() -> None:
    client = (REPO_ROOT / "examples" / "ws_browser_client.html").read_text(encoding="utf-8")

    assert 'msg.type === "clear"' in client
    assert "scheduledSources.delete(src)" in client
    assert "src.stop()" in client


def test_webtransport_browser_client_forwards_query_token_without_displaying_it() -> None:
    source = (REPO_ROOT / "examples" / "webtransport_browser_client.html").read_text(
        encoding="utf-8"
    )

    assert 'new URLSearchParams(location.search).get("token")' in source
    assert "encodeURIComponent(WT_TOKEN)" in source
    assert '"?token=<redacted>"' in source


@pytest.mark.parametrize("path", ["webrtc_server.py", "ec2_webrtc/deploy.sh"])
def test_webrtc_examples_show_the_signaling_token_only_in_the_url_fragment(path: str) -> None:
    """A query token would be sent to the server and written to access logs."""
    source = (REPO_ROOT / "examples" / path).read_text(encoding="utf-8")

    assert "#token=" in source
    assert "?token=" not in source
