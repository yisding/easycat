"""The page of the browser mode, and the messages that it gets from the server."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import easycat.transports.webrtc as webrtc_mod
from easycat.events import EventBus
from easycat.transports.webrtc import WebRTCTransport, WebRTCTransportConfig

from ._webrtc_fakes import (
    _HAS_WEBRTC_DEPS,
    _FakeEventsChannel,
    _FakeOfferRequest,
    _FakeRTCPeerConnection,
    _FakeWeb,
    _install_fake_webrtc_modules,
    _UsesPytestTcpPortFactory,
)

PAGE = (Path(webrtc_mod.__file__).parent / "static" / "webrtc_client.html").read_text("utf-8")


class TestWebRTCBrowserEventChannel:
    """The browser-created "events" data channel carries session events."""

    async def test_offer_captures_events_data_channel(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        response = await transport._handle_offer(_FakeOfferRequest())
        assert response.status == 200

        pc = _FakeRTCPeerConnection.instances[-1]
        unrelated = _FakeEventsChannel()
        unrelated.label = "chat"
        pc._handlers["datachannel"](unrelated)
        assert transport._events_channel is None

        channel = _FakeEventsChannel()
        pc._handlers["datachannel"](channel)
        assert transport._events_channel is channel

    async def test_replacement_offer_drops_stale_events_channel(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        await transport._handle_offer(_FakeOfferRequest())
        stale_pc = _FakeRTCPeerConnection.instances[-1]
        stale_channel = _FakeEventsChannel()
        stale_pc._handlers["datachannel"](stale_channel)
        assert transport._events_channel is stale_channel

        await transport._handle_offer(_FakeOfferRequest())
        assert transport._events_channel is None

        # Stale-peer datachannel callbacks must not resurrect the slot.
        stale_pc._handlers["datachannel"](_FakeEventsChannel())
        assert transport._events_channel is None

    async def test_send_client_event_serializes_to_open_channel(self):
        transport = WebRTCTransport()
        channel = _FakeEventsChannel()
        transport._events_channel = channel

        await transport._send_client_event({"type": "stt_final", "text": "hi", "turn_id": "t1"})

        assert [json.loads(item) for item in channel.sent] == [
            {"type": "stt_final", "text": "hi", "turn_id": "t1"}
        ]

    async def test_send_client_event_noop_without_open_channel(self):
        transport = WebRTCTransport()

        await transport._send_client_event({"type": "stt_final", "text": "hi"})

        closed = _FakeEventsChannel(ready_state="closed")
        transport._events_channel = closed
        await transport._send_client_event({"type": "stt_final", "text": "hi"})
        assert closed.sent == []


def test_the_page_shows_the_conversation_and_hides_the_token() -> None:
    assert 'pc.createDataChannel("events")' in PAGE
    assert 'id="transcript"' in PAGE
    assert 'id="latency"' in PAGE
    assert 'id="interruption"' in PAGE
    assert "handleServerEvent" in PAGE
    for message_type in (
        "stt_partial",
        "stt_final",
        "agent_delta",
        "agent_final",
        "turn_started",
        "interruption",
        "turn_latency",
    ):
        assert f'"{message_type}"' in PAGE
    assert 'new URLSearchParams(current.hash.replace(/^#/, ""))' in PAGE
    assert 'current.searchParams.has("token")' in PAGE
    assert 'current.searchParams.get("token")' not in PAGE
    assert "Ignoring ?token= bootstrap" in PAGE
    assert 'history.replaceState(null, "",' in PAGE
    assert '<meta name="referrer" content="no-referrer">' in PAGE
    assert "authHeaders(" in PAGE


def test_the_page_reports_its_statistics_at_four_moments() -> None:
    # The client prefixes its requests with the ``?webrtc=`` base, so the page
    # also works behind a proxy that serves this app under a path.
    assert 'fetch(baseUrl + WEBRTC_BASE + "/stats"' in PAGE
    assert 'safeWebRTCBase(new URLSearchParams(location.search).get("webrtc") || "")' in PAGE
    for label in (
        "before_speech",
        "client_speech_end",
        "first_received_audio",
        "teardown",
    ):
        assert f'postStatsSnapshot("{label}"' in PAGE


def test_the_page_connects_when_the_stun_server_does_not_answer() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = re.search(r"var ICE_GATHERING_LIMIT_MS = .*?\n}\n", PAGE, re.DOTALL)
    assert source is not None
    # This peer never stops looking for addresses.
    script = (
        source[0]
        + """
      ICE_GATHERING_LIMIT_MS = 20;
      const peer = { iceGatheringState: "gathering", addEventListener() {} };
      iceGathered(peer).then(() => process.stdout.write("offered"));
    """
    )
    done = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    assert done.stdout == "offered"


@pytest.mark.integration_socket
@pytest.mark.skipif(not _HAS_WEBRTC_DEPS, reason="aiortc/aiohttp not installed")
class TestServedPage(_UsesPytestTcpPortFactory):
    async def test_the_transport_serves_the_page(self):
        import aiohttp

        port = self._unused_port()
        transport = WebRTCTransport(WebRTCTransportConfig(host="127.0.0.1", port=port))

        await transport.connect()
        try:
            async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
                async with session.get(f"http://127.0.0.1:{port}/webrtc_client.html") as resp:
                    assert resp.status == 200
                    html = await resp.text()
        finally:
            await transport.disconnect()

        assert html == PAGE

    async def test_connect_wires_browser_event_forwarder_to_session_bus(self):
        from easycat.events import STTFinal

        port = self._unused_port()
        transport = WebRTCTransport(WebRTCTransportConfig(host="127.0.0.1", port=port))
        bus = EventBus()
        transport._event_bus = bus  # Session attaches the bus pre-connect.

        await transport.connect()
        try:
            channel = _FakeEventsChannel()
            transport._events_channel = channel
            await bus.emit(STTFinal(text="hello", turn_id="t1"))
            forwarder = transport._browser_event_forwarder
            assert forwarder is not None
            await asyncio.wait_for(forwarder._send_queue.join(), timeout=5)
            payloads = [json.loads(item) for item in channel.sent]
            assert payloads == [{"type": "stt_final", "text": "hello", "turn_id": "t1"}]
        finally:
            await transport.disconnect()

        # Teardown unsubscribes: further events are not forwarded.
        channel.sent.clear()
        await bus.emit(STTFinal(text="late", turn_id="t2"))
        assert channel.sent == []
