"""Shared transport protocol and teardown conformance tests."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from easycat.events import CallAnswered, EventBus, TransportDegraded
from easycat.providers import Transport, default_echo_cancellation_enabled
from easycat.transports.local import LocalTransport, LocalTransportConfig
from easycat.transports.telnyx import (
    TelnyxConnectionTransport,
    TelnyxTransport,
    TelnyxTransportConfig,
)
from easycat.transports.twilio import (
    TwilioConnectionTransport,
    TwilioTransport,
    TwilioTransportConfig,
)
from easycat.transports.webrtc import WebRTCTransport
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import (
    WebSocketConnectionTransport,
    WebSocketTransport,
    WebSocketTransportConfig,
)
from easycat.transports.webtransport import (
    WebTransportConnectionTransport,
    WebTransportTransport,
    WebTransportTransportConfig,
)

from ._webtransport_helpers import _build_connection_transport
from .conftest import make_chunk

_make_chunk = make_chunk


class _FakeServerWS:
    """Minimal stand-in for a live server WebSocket connection."""

    def __init__(self) -> None:
        self.request = object()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None


class _RemoteEOFWebSocket:
    """Minimal connection that reaches remote EOF without local teardown."""

    def __init__(
        self,
        messages: tuple[str, ...] = (),
        *,
        release_eof: asyncio.Event | None = None,
    ) -> None:
        self._messages = iter(messages)
        self._release_eof = release_eof
        self.close_calls = 0

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        try:
            return next(self._messages)
        except StopIteration:
            if self._release_eof is not None:
                await self._release_eof.wait()
            raise StopAsyncIteration from None

    async def send(self, _message: str | bytes) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_calls += 1


def _twilio_start_msg() -> str:
    return json.dumps(
        {
            "event": "start",
            "streamSid": "MZ123",
            "start": {"streamSid": "MZ123", "callSid": "CA456"},
        }
    )


def _make_connection_transports() -> dict[str, Any]:
    """Build one bare instance of every transport that owns a ``disconnect``."""

    return {
        "websocket_server": WebSocketTransport(),
        "websocket_connection": WebSocketConnectionTransport(
            _FakeServerWS(),  # type: ignore[arg-type]
        ),
        "webrtc": WebRTCTransport(),
        "webtransport_connection": WebTransportConnectionTransport(),
        "local": LocalTransport(),
    }


def test_connection_transports_expose_handshake_request() -> None:
    ws = _FakeServerWS()

    assert WebSocketConnectionTransport(ws).request is ws.request
    assert TwilioConnectionTransport(ws).request is ws.request


def test_webrtc_transport_offer_request_defaults_to_none() -> None:
    assert WebRTCTransport().offer_request is None


@pytest.mark.parametrize(
    ("config", "transports", "echo_reaches_easycat"),
    [
        (LocalTransportConfig, [LocalTransport], True),
        (WebRTCTransportConfig, [WebRTCTransport], True),
        (WebSocketTransportConfig, [WebSocketTransport, WebSocketConnectionTransport], False),
        (
            WebTransportTransportConfig,
            [WebTransportTransport, WebTransportConnectionTransport],
            False,
        ),
        (TwilioTransportConfig, [TwilioTransport, TwilioConnectionTransport], False),
        (TelnyxTransportConfig, [TelnyxTransport, TelnyxConnectionTransport], False),
    ],
)
def test_a_config_and_its_transports_agree_on_echo_cancellation(
    config: type, transports: list[type], echo_reaches_easycat: bool
) -> None:
    described = {default_echo_cancellation_enabled(kind) for kind in (config, *transports)}
    assert described == {echo_reaches_easycat}


class TestEmitTaskDrain:
    """Fire-and-forget _emit_degraded tasks are drained on disconnect."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport_name", sorted(_make_connection_transports()))
    async def test_disconnect_drains_pending_emit_tasks(self, transport_name):
        from easycat.events import TransportDegraded

        transport = _make_connection_transports()[transport_name]
        bus = EventBus()
        seen: list[TransportDegraded] = []

        async def slow_handler(event):
            await asyncio.sleep(0)
            seen.append(event)

        bus.subscribe(TransportDegraded, slow_handler)
        transport._event_bus = bus
        transport._connected = True  # let disconnect() run its teardown

        transport._emit_degraded("inbound_queue_full", "dropped a frame")
        assert transport._emit_tasks  # task is scheduled but not yet awaited

        await transport.disconnect()

        # disconnect() awaited the pending emit, so nothing dangles.
        assert transport._emit_tasks == set()
        assert len(seen) == 1


class TestRemoteFirstDisconnect:
    @pytest.mark.asyncio
    async def test_websocket_disconnect_releases_resources_after_remote_eof(self):
        release_eof = asyncio.Event()
        ws = _RemoteEOFWebSocket(release_eof=release_eof)
        bus = EventBus()
        degraded: list[TransportDegraded] = []

        async def capture_degraded(event: TransportDegraded) -> None:
            await asyncio.sleep(0)
            degraded.append(event)

        bus.subscribe(TransportDegraded, capture_degraded)
        transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
        transport._event_bus = bus
        await transport.connect()
        receive_task = transport._receive_task
        assert receive_task is not None
        forwarder = transport._browser_event_forwarder
        assert forwarder is not None
        release_eof.set()
        await receive_task
        assert not transport.is_connected
        assert transport._browser_event_forwarder is None
        assert not forwarder._subscriptions
        with pytest.raises(RuntimeError, match="accepted connection is already closed"):
            await transport.connect()
        transport._emit_degraded("audit_remote_eof")
        assert transport._emit_tasks

        await transport.disconnect()

        assert transport._receive_task is None
        assert transport._browser_event_forwarder is None
        # Remote EOF already completed the socket lifecycle, so disconnect()
        # only drains local bookkeeping and does not close the socket again.
        assert ws.close_calls == 0
        assert transport._emit_tasks == set()
        assert len(degraded) == 1

        await transport.disconnect()
        assert ws.close_calls == 0

    @pytest.mark.asyncio
    async def test_twilio_disconnect_releases_resources_after_remote_eof(self):
        ws = _RemoteEOFWebSocket((_twilio_start_msg(),))
        bus = EventBus()
        degraded: list[TransportDegraded] = []

        async def capture_degraded(event: TransportDegraded) -> None:
            await asyncio.sleep(0)
            degraded.append(event)

        bus.subscribe(TransportDegraded, capture_degraded)
        transport = TwilioConnectionTransport(  # type: ignore[arg-type]
            ws,
            event_bus=bus,
        )
        await transport.connect()
        receive_task = transport._receive_task
        assert receive_task is not None
        await receive_task
        assert not transport.is_connected
        assert transport._call_identity is not None
        assert transport._call_ended_emitted

        transport._emit_degraded("audit_remote_eof")
        assert transport._emit_tasks

        await transport.disconnect()

        assert transport._receive_task is None
        assert transport._call_identity is None
        assert not transport._call_ended_emitted
        assert ws.close_calls == 1
        assert transport._emit_tasks == set()
        assert len(degraded) == 1

        await transport.disconnect()
        assert ws.close_calls == 1

    @pytest.mark.asyncio
    async def test_twilio_self_disconnect_does_not_rearm_call_ended_latch(self):
        ws = _RemoteEOFWebSocket((_twilio_start_msg(),))
        bus = EventBus()
        transport = TwilioConnectionTransport(  # type: ignore[arg-type]
            ws,
            event_bus=bus,
        )

        async def disconnect_on_answered(_event: CallAnswered) -> None:
            await asyncio.sleep(0)
            await transport.disconnect()

        bus.subscribe(CallAnswered, disconnect_on_answered)
        await transport.connect()
        receive_task = transport._receive_task
        assert receive_task is not None
        await receive_task

        assert transport._receive_task is None
        assert not transport.is_connected
        assert not transport._call_ended_emitted
        assert ws.close_calls == 1

        await transport.disconnect()
        assert ws.close_calls == 1


@pytest.mark.parametrize(
    "build",
    [
        LocalTransport,
        WebSocketTransport,
        lambda: WebSocketConnectionTransport(_FakeServerWS()),
        TwilioTransport,
        lambda: TwilioConnectionTransport(_FakeServerWS()),
        TelnyxTransport,
        WebRTCTransport,
        lambda: WebTransportTransport(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem")
        ),
        _build_connection_transport,
    ],
    ids=[
        "local",
        "websocket",
        "websocket-connection",
        "twilio",
        "twilio-connection",
        "telnyx",
        "webrtc",
        "webtransport",
        "webtransport-connection",
    ],
)
def test_transport_satisfies_the_protocol_and_starts_disconnected(build) -> None:
    transport = build()

    assert isinstance(transport, Transport)
    assert transport.is_connected is False
    if hasattr(type(transport), "has_client"):
        assert transport.has_client is False
