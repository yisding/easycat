"""``WebSocketConnectionTransport`` and ``TwilioConnectionTransport`` over a real socket."""

from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from easycat.audio.format import AudioChunk
from easycat.transports.twilio import (
    TwilioConnectionTransport,
)
from easycat.transports.websocket import WebSocketConnectionTransport

from ._phone_sockets import PhoneSocket
from ._webrtc_fakes import _UsesPytestTcpPortFactory

pytestmark = pytest.mark.integration_socket


class TestWebSocketConnectionTransport(_UsesPytestTcpPortFactory):
    def test_request_exposes_underlying_handshake(self) -> None:
        ws = PhoneSocket(path="/media")
        transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]

        assert transport.request is ws.request

    async def test_connect_disconnect(self):
        port = self._unused_port()
        transport_holder: list[WebSocketConnectionTransport] = []

        async def handler(ws):
            t = WebSocketConnectionTransport(ws)
            transport_holder.append(t)
            await t.connect()
            assert t.is_connected
            # Keep alive until client disconnects.
            await ws.wait_closed()

        server = await websockets.serve(handler, "127.0.0.1", port)
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            ready = await ws.recv()
            assert json.loads(ready)["type"] == "ready"
            # Transport should be connected.
            await asyncio.sleep(0.05)
            assert transport_holder[0].is_connected

        # Client disconnected — give receive loop time to notice.
        await asyncio.sleep(0.1)
        transport = transport_holder[0]
        await transport.disconnect()
        assert not transport.is_connected

        server.close()
        await server.wait_closed()

    async def test_non_object_control_frame_does_not_end_receive_loop(self):
        port = self._unused_port()
        transport_holder: list[WebSocketConnectionTransport] = []

        async def handler(ws):
            t = WebSocketConnectionTransport(ws)
            transport_holder.append(t)
            await t.connect()
            await ws.wait_closed()
            await t.disconnect()

        server = await websockets.serve(handler, "127.0.0.1", port)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.recv()  # ready
            await ws.send("[]")
            await asyncio.sleep(0.1)
            transport = transport_holder[0]
            assert transport._receive_task is not None
            assert not transport._receive_task.done()
            assert transport.is_connected

        server.close()
        await server.wait_closed()

    async def test_client_disconnect_ends_receive(self):
        port = self._unused_port()
        received: list[AudioChunk] = []
        collect_done = asyncio.Event()

        async def handler(ws):
            t = WebSocketConnectionTransport(ws)
            await t.connect()
            async for chunk in t.receive_audio():
                received.append(chunk)
            collect_done.set()

        server = await websockets.serve(handler, "127.0.0.1", port)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.recv()  # ready
            await ws.send(bytes(320))
            await asyncio.sleep(0.05)

        # Client disconnected; handler should finish.
        await asyncio.wait_for(collect_done.wait(), timeout=2.0)
        assert len(received) == 1

        server.close()
        await server.wait_closed()

    async def test_disconnect_idempotent(self):
        port = self._unused_port()

        async def handler(ws):
            t = WebSocketConnectionTransport(ws)
            await t.connect()
            await t.disconnect()
            await t.disconnect()  # Should not raise.

        server = await websockets.serve(handler, "127.0.0.1", port)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.recv()  # ready
            await asyncio.sleep(0.1)

        server.close()
        await server.wait_closed()

    async def test_connect_idempotent(self):
        port = self._unused_port()
        ready_count = 0

        async def handler(ws):
            t = WebSocketConnectionTransport(ws)
            await t.connect()
            await t.connect()  # Should be a no-op.
            await ws.wait_closed()
            await t.disconnect()

        server = await websockets.serve(handler, "127.0.0.1", port)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            ready = await ws.recv()
            assert json.loads(ready)["type"] == "ready"
            ready_count += 1
            # Second connect is a no-op, so no second ready message.
            try:
                await asyncio.wait_for(ws.recv(), timeout=0.2)
                ready_count += 1
            except (TimeoutError, websockets.exceptions.ConnectionClosed):
                pass

        server.close()
        await server.wait_closed()
        assert ready_count == 1


class TestTwilioConnectionTransport(_UsesPytestTcpPortFactory):
    def test_request_exposes_underlying_handshake(self) -> None:
        ws = PhoneSocket(path="/media")
        transport = TwilioConnectionTransport(ws)  # type: ignore[arg-type]

        assert transport.request is ws.request

    async def test_connect_disconnect(self):
        port = self._unused_port()
        transport_holder: list[TwilioConnectionTransport] = []

        async def handler(ws):
            t = TwilioConnectionTransport(ws)
            transport_holder.append(t)
            await t.connect()
            assert t.is_connected
            await ws.wait_closed()
            await t.disconnect()

        server = await websockets.serve(handler, "127.0.0.1", port)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as _ws:
            await asyncio.sleep(0.05)
            assert transport_holder[0].is_connected

        await asyncio.sleep(0.1)
        server.close()
        await server.wait_closed()

    async def test_malformed_frames_do_not_end_receive_loop(self):
        port = self._unused_port()
        transport_holder: list[TwilioConnectionTransport] = []

        async def handler(ws):
            t = TwilioConnectionTransport(ws)
            transport_holder.append(t)
            await t.connect()
            await ws.wait_closed()
            await t.disconnect()

        server = await websockets.serve(handler, "127.0.0.1", port)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(b"\xff")
            await ws.send("[]")
            await ws.send(json.dumps({"event": "start", "start": []}))
            await asyncio.sleep(0.1)
            transport = transport_holder[0]
            assert transport._receive_task is not None
            assert not transport._receive_task.done()
            assert transport.is_connected
            assert transport.stream_sid is None

        server.close()
        await server.wait_closed()
