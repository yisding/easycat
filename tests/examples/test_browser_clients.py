"""The web pages that talk to a bot."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_the_page_of_the_browser_mode_shows_the_conversation_and_the_latency() -> None:
    client = (
        REPO_ROOT / "src" / "easycat" / "transports" / "static" / "webrtc_client.html"
    ).read_text(encoding="utf-8")

    assert 'pc.createDataChannel("events")' in client
    assert 'id="transcript"' in client
    assert 'id="latency"' in client
    assert 'id="interruption"' in client
    assert 'id="debuggerLink"' in client
    for message_type in (
        "stt_partial",
        "stt_final",
        "agent_delta",
        "agent_final",
        "turn_started",
        "interruption",
        "turn_latency",
    ):
        assert f'"{message_type}"' in client, f"client misses {message_type} handling"
    # The token is in the fragment, which a browser does not send to the server. A token
    # in the query is ignored, and removed from the address bar.
    assert 'new URLSearchParams(current.hash.replace(/^#/, ""))' in client
    assert 'current.searchParams.has("token")' in client
    assert 'current.searchParams.get("token")' not in client
    assert "Ignoring ?token= bootstrap" in client
    assert 'history.replaceState(null, "",' in client
    assert '<meta name="referrer" content="no-referrer">' in client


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
