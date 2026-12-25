"""``WebSocketConnectionTransport``: one socket that a server has accepted."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest
import websockets

from easycat._internal.task_scope import RuntimeScope, RuntimeSupervisor
from easycat.audio.format import AudioChunk
from easycat.transports.websocket import WebSocketConnectionTransport

from ._sockets import FailsFirstClose, FakeSocket
from ._webrtc_fakes import _UsesPytestTcpPortFactory


class _ClosingReadyWebSocket:
    async def send(self, _message: str | bytes) -> None:
        raise websockets.exceptions.ConnectionClosed(None, None)


class _BlockingReadyWebSocket:
    def __init__(self) -> None:
        self.send_started = asyncio.Event()
        self.closed = False

    async def send(self, _message: str | bytes) -> None:
        self.send_started.set()
        await asyncio.Event().wait()

    async def close(self, code: int = 1000) -> None:
        self.closed = True


class _FailingReadyWebSocket:
    def __init__(self) -> None:
        self.closed = False

    async def send(self, _message: str | bytes) -> None:
        raise RuntimeError("ready send failed")

    async def close(self, code: int = 1000) -> None:
        self.closed = True


def test_connection_transport_handles_start_and_stop_control_messages(
    caplog: pytest.LogCaptureFixture,
):
    transport = WebSocketConnectionTransport(object())  # type: ignore[arg-type]

    with caplog.at_level(logging.DEBUG, logger="easycat.transports.websocket"):
        transport._handle_control_message('{"type":"start"}')
        transport._handle_control_message('{"type":"stop"}')

    assert "Client sent start signal" in caplog.messages
    assert "Client sent stop signal" in caplog.messages


async def test_connection_transport_ready_disconnect_is_not_raised():
    transport = WebSocketConnectionTransport(_ClosingReadyWebSocket())  # type: ignore[arg-type]

    await transport.connect()

    assert transport.is_connected is False
    assert transport._ws is None
    assert transport._receive_task is None
    assert transport._in_queue.get_nowait() is None


async def test_connection_receive_loop_attaches_to_transport_scope():
    class _ConnectedWebSocket:
        def __init__(self) -> None:
            self.receive_started = asyncio.Event()
            self.close_calls = 0

        async def send(self, _message: str | bytes) -> None:
            return None

        async def close(self, code: int = 1000) -> None:
            self.close_calls += 1

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            self.receive_started.set()
            await asyncio.Event().wait()
            raise StopAsyncIteration

    ws = _ConnectedWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    root = RuntimeScope.create_root(
        name="session",
        root_id="test-root:websocket-receive",
        supervisor=RuntimeSupervisor(capacity=1),
        survivor_capacity=1,
    )
    transport.set_runtime_scope(root, name="transport-runtime")

    await transport.connect()
    await ws.receive_started.wait()
    connection = transport._connection_epoch.capture()

    assert root.tasks("websocket_receive") == (transport._receive_task,)
    assert "transport-receive" in root.cohorts(force=False)
    assert connection.guard()
    assert connection.value is ws

    await transport.disconnect()

    assert not connection.guard()
    assert transport._connection_epoch.capture().value is None
    assert not root.tasks("websocket_receive")
    assert ws.close_calls == 1


async def test_connection_transport_clear_audio_close_race_is_not_raised():
    transport = WebSocketConnectionTransport(_ClosingReadyWebSocket())  # type: ignore[arg-type]
    transport._connected = True

    await transport.clear_audio()

    assert transport._ws is None


def test_connection_transport_ignores_large_integer_control_message():
    transport = WebSocketConnectionTransport(object())  # type: ignore[arg-type]

    transport._handle_control_message('{"type":' + "9" * 5000 + "}")
    transport._handle_control_message('{"type":"config","sample_rate":24000}')

    assert transport._audio_format.sample_rate == 24000


async def test_connection_transport_connect_cancellation_keeps_socket_for_disconnect():
    ws = _BlockingReadyWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]

    connect_task = asyncio.create_task(transport.connect())
    await ws.send_started.wait()
    connect_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connect_task

    assert transport.is_connected is False
    assert transport._ws is ws
    await transport.disconnect()
    assert ws.closed is True
    assert transport._ws is None


async def test_connection_transport_ready_error_keeps_socket_for_disconnect():
    ws = _FailingReadyWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="ready send failed"):
        await transport.connect()

    assert transport.is_connected is False
    assert transport._ws is ws
    await transport.disconnect()
    assert ws.closed is True
    assert transport._ws is None


async def test_connection_transport_concurrent_connects_share_ready_failure():
    class _DeferredFailingReadyWebSocket:
        def __init__(self) -> None:
            self.send_started = asyncio.Event()
            self.release_send = asyncio.Event()
            self.closed = False

        async def send(self, _message: str | bytes) -> None:
            self.send_started.set()
            await self.release_send.wait()
            raise RuntimeError("ready send failed")

        async def close(self, code: int = 1000) -> None:
            self.closed = True

    ws = _DeferredFailingReadyWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    first = asyncio.create_task(transport.connect())
    await ws.send_started.wait()
    second = asyncio.create_task(transport.connect())
    await asyncio.sleep(0)

    assert not second.done()
    assert transport._receive_task is None
    assert transport._lifecycle_tasks.active("websocket-connection-connect")

    ws.release_send.set()
    with pytest.raises(RuntimeError, match="ready send failed"):
        await first
    with pytest.raises(RuntimeError, match="ready send failed"):
        await second

    assert not transport._lifecycle_tasks.active("websocket-connection-connect")
    assert transport.is_connected is False
    assert transport._ws is ws
    await transport.disconnect()
    assert ws.closed is True


async def test_connection_transport_concurrent_disconnects_share_close_failure():
    class _BlockingFailOnceCloseWebSocket:
        def __init__(self) -> None:
            self.close_calls = 0
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()

        async def close(self, code: int = 1000) -> None:
            self.close_calls += 1
            if self.close_calls == 1:
                self.close_started.set()
                await self.release_close.wait()
                raise RuntimeError("socket close failed")

    ws = _BlockingFailOnceCloseWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    transport._connected = True

    first = asyncio.create_task(transport.disconnect())
    await ws.close_started.wait()
    second = asyncio.create_task(transport.disconnect())
    await asyncio.sleep(0)

    assert not second.done()
    assert ws.close_calls == 1
    assert transport._lifecycle_tasks.active("websocket-connection-disconnect")

    ws.release_close.set()
    with pytest.raises(RuntimeError, match="socket close failed"):
        await first
    with pytest.raises(RuntimeError, match="socket close failed"):
        await second

    assert not transport._lifecycle_tasks.active("websocket-connection-disconnect")
    assert ws.close_calls == 1
    assert transport._ws is ws
    assert isinstance(transport._disconnect_cleanup_error, RuntimeError)

    await transport.disconnect()

    assert ws.close_calls == 2
    assert transport._ws is None
    assert transport._disconnect_cleanup_error is None


async def test_connection_transport_disconnect_follower_cancellation_is_shielded():
    class _BlockingCloseWebSocket:
        def __init__(self) -> None:
            self.close_calls = 0
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()

        async def close(self, code: int = 1000) -> None:
            self.close_calls += 1
            self.close_started.set()
            await self.release_close.wait()

    ws = _BlockingCloseWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    transport._connected = True

    leader = asyncio.create_task(transport.disconnect())
    await ws.close_started.wait()
    follower = asyncio.create_task(transport.disconnect())
    await asyncio.sleep(0)

    follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower

    assert not leader.done()
    assert ws.close_calls == 1

    ws.release_close.set()
    await leader

    assert ws.close_calls == 1
    assert transport._ws is None


async def test_connection_transport_disconnect_emit_observer_does_not_join_itself():
    class _BlockingCloseWebSocket:
        def __init__(self) -> None:
            self.close_calls = 0
            self.close_started = asyncio.Event()
            self.release_close = asyncio.Event()

        async def close(self, code: int = 1000) -> None:
            self.close_calls += 1
            self.close_started.set()
            await self.release_close.wait()

    ws = _BlockingCloseWebSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    transport._connected = True

    disconnecting = asyncio.create_task(transport.disconnect())
    await ws.close_started.wait()

    reentrant = asyncio.create_task(transport.disconnect())
    transport._event_tasks.adopt_task(reentrant)
    await asyncio.wait_for(reentrant, timeout=1)

    ws.release_close.set()
    await disconnecting

    assert ws.close_calls == 1
    assert transport._ws is None


async def test_connection_transport_emit_observer_can_initiate_disconnect():
    ws = FakeSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    transport._connected = True

    initiated = asyncio.create_task(transport.disconnect())
    transport._event_tasks.adopt_task(initiated)

    await asyncio.wait_for(initiated, timeout=1)

    assert ws.close_calls == 1
    assert transport._ws is None


async def test_connection_transport_retries_failed_socket_close() -> None:
    ws = FailsFirstClose()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    transport._connected = True

    with pytest.raises(RuntimeError, match="socket close failed"):
        await transport.disconnect()

    assert transport.is_connected is False
    assert transport._ws is ws
    assert transport._disconnect_cleanup_error is not None
    with pytest.raises(RuntimeError, match="cleanup is incomplete"):
        await transport.connect()

    await transport.disconnect()

    assert ws.close_calls == 2
    assert transport._ws is None
    assert transport._disconnect_cleanup_error is None


async def test_connection_disconnect_preserves_caller_cancellation_and_cleanup_ownership() -> None:
    ws = FakeSocket()
    transport = WebSocketConnectionTransport(ws)  # type: ignore[arg-type]
    transport._connected = True
    child_cancelled = asyncio.Event()
    release_child = asyncio.Event()

    async def cancellation_resistant_receive_loop() -> None:
        while not release_child.is_set():
            try:
                await release_child.wait()
            except asyncio.CancelledError:
                child_cancelled.set()

    transport._receive_task = asyncio.create_task(cancellation_resistant_receive_loop())
    disconnecting = asyncio.create_task(transport.disconnect())
    await child_cancelled.wait()

    disconnecting.cancel()
    release_child.set()
    with pytest.raises(asyncio.CancelledError):
        await disconnecting

    assert ws.close_calls == 0
    assert transport._ws is ws
    assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
    with pytest.raises(RuntimeError, match="cleanup is incomplete"):
        await transport.connect()

    await transport.disconnect()

    assert ws.close_calls == 1
    assert transport._ws is None
    assert transport._disconnect_cleanup_error is None


@pytest.mark.integration_socket
class TestOverARealSocket(_UsesPytestTcpPortFactory):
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
