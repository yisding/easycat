"""A Twilio call begins and ends, also when two of these happen at once."""

from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from easycat._internal.task_scope import RuntimeScope, RuntimeSupervisor
from easycat.audio.g711 import pcm16_to_mulaw
from easycat.events import CallAnswered, CallEnded, EventBus
from easycat.telephony.stream_tokens import STREAM_TOKEN_PARAMETER, StreamTokenStore
from easycat.transports.twilio import (
    TwilioConnectionTransport,
    TwilioTransport,
    TwilioTransportConfig,
)

from ._sockets import FailsFirstClose, FakeSocket, twilio_media, twilio_start, twilio_stop
from ._webrtc_fakes import _UsesPytestTcpPortFactory
from .conftest import make_chunk


class TestTwilioConnectionLifecycle:
    async def test_deferred_start_handler_failure_rolls_back_connection(self) -> None:
        store = StreamTokenStore()
        ws = FakeSocket(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: store.issue()},
            )
        )
        bus = EventBus(handler_error_policy="raise")

        async def fail_start(_event: CallAnswered) -> None:
            raise RuntimeError("strict handler failed")

        bus.subscribe(CallAnswered, fail_start)
        transport = TwilioConnectionTransport(
            ws,
            event_bus=bus,
            config=TwilioTransportConfig(stream_token_validator=store.consume_start),
        )
        assert await transport.wait_for_start()

        with pytest.raises(RuntimeError, match="strict handler failed"):
            await transport.connect()

        assert not transport.is_connected
        assert transport._receive_task is None
        assert ws.closed_with == ()

    async def test_cancelled_deferred_start_closes_and_rolls_back(self) -> None:
        store = StreamTokenStore()
        ws = FakeSocket(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: store.issue()},
            )
        )
        bus = EventBus()
        entered = asyncio.Event()

        async def block_start(_event: CallAnswered) -> None:
            entered.set()
            await asyncio.Event().wait()

        bus.subscribe(CallAnswered, block_start)
        transport = TwilioConnectionTransport(
            ws,
            event_bus=bus,
            config=TwilioTransportConfig(stream_token_validator=store.consume_start),
        )
        assert await transport.wait_for_start()
        connecting = asyncio.create_task(transport.connect())
        await entered.wait()

        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connecting

        assert not transport.is_connected
        assert transport._receive_task is None
        assert ws.closed_with == ()

    async def test_disconnect_during_deferred_start_does_not_spawn_receiver(
        self,
    ) -> None:
        store = StreamTokenStore()
        ws = FakeSocket(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: store.issue()},
            )
        )
        bus = EventBus()
        entered = asyncio.Event()
        release = asyncio.Event()

        async def block_start(_event: CallAnswered) -> None:
            entered.set()
            await release.wait()

        bus.subscribe(CallAnswered, block_start)
        transport = TwilioConnectionTransport(
            ws,
            event_bus=bus,
            config=TwilioTransportConfig(stream_token_validator=store.consume_start),
        )
        assert await transport.wait_for_start()
        connecting = asyncio.create_task(transport.connect())
        await entered.wait()

        await transport.disconnect()
        release.set()

        with pytest.raises(ConnectionError, match="disconnected during connect"):
            await connecting
        assert not transport.is_connected
        assert transport._receive_task is None

    async def test_concurrent_connect_waits_for_and_shares_tentative_start_failure(
        self,
    ) -> None:
        class _DeferredFailureTransport(TwilioConnectionTransport):
            def __init__(self, ws: FakeSocket) -> None:
                super().__init__(ws)
                self.start_entered = asyncio.Event()
                self.release_start = asyncio.Event()
                self._pending_start_message = {"event": "start"}

            async def _accept_start(
                self,
                *args: object,
                **kwargs: object,
            ) -> bool:
                self.start_entered.set()
                await self.release_start.wait()
                raise RuntimeError("deferred start failed")

        ws = FakeSocket()
        transport = _DeferredFailureTransport(ws)
        first = asyncio.create_task(transport.connect())
        await transport.start_entered.wait()
        second = asyncio.create_task(transport.connect())
        await asyncio.sleep(0)

        assert not second.done()
        assert transport._receive_task is None
        assert transport._lifecycle_tasks.active("twilio-connection-connect")

        transport.release_start.set()
        with pytest.raises(RuntimeError, match="deferred start failed"):
            await first
        with pytest.raises(RuntimeError, match="deferred start failed"):
            await second

        assert not transport._lifecycle_tasks.active("twilio-connection-connect")
        assert not transport.is_connected
        assert transport._receive_task is None
        assert ws.closed_with == ()

    async def test_receive_task_uses_attached_transport_scope(self) -> None:
        ws = FakeSocket()
        transport = TwilioConnectionTransport(ws)
        root = RuntimeScope.create_root(
            name="session",
            root_id="test-root:twilio-receive",
            supervisor=RuntimeSupervisor(capacity=1),
            survivor_capacity=1,
        )
        transport.set_runtime_scope(root, name="transport-runtime")

        await transport.connect()
        await ws.entered.wait()
        connection = transport._connection_epoch.capture()

        assert root.tasks("twilio_receive") == (transport._receive_task,)
        assert "transport-receive" in root.cohorts(force=False)
        assert connection.guard()
        assert connection.value is ws

        await transport.disconnect()

        assert not connection.guard()
        assert transport._connection_epoch.capture().value is None
        assert not root.tasks("twilio_receive")
        assert ws.closed_with == ()

    async def test_remote_eof_consumes_accepted_socket_until_disconnect_cleanup(
        self,
    ) -> None:
        ws = FakeSocket()
        transport = TwilioConnectionTransport(ws)
        await transport.connect()
        receive_task = transport._receive_task
        assert receive_task is not None
        await ws.entered.wait()
        connection = transport._connection_epoch.capture()
        assert connection.guard()
        assert connection.value is ws
        ws.release.set()
        await receive_task

        assert not transport.is_connected
        assert not connection.guard()
        assert transport._connection_epoch.capture().value is None
        assert transport._socket_close_pending is True
        with pytest.raises(RuntimeError, match="has ended; call disconnect"):
            await transport.connect()

        assert transport._receive_task is receive_task
        await transport.disconnect()
        assert transport._socket_close_pending is False
        assert ws.closed_with == ()

    async def test_connect_queued_behind_disconnect_cannot_republish_closed_socket(
        self,
    ) -> None:
        class _BlockingCloseWebSocket(FakeSocket):
            def __init__(self) -> None:
                super().__init__()
                self.close_entered = asyncio.Event()
                self.release_close = asyncio.Event()

            async def close(self, *args: object) -> None:
                self.close_entered.set()
                await self.release_close.wait()
                await super().close(*args)

        ws = _BlockingCloseWebSocket()
        transport = TwilioConnectionTransport(ws)
        transport._connected = True

        disconnecting = asyncio.create_task(transport.disconnect())
        await ws.close_entered.wait()
        connecting = asyncio.create_task(transport.connect())
        await asyncio.sleep(0)

        assert not connecting.done()

        ws.release_close.set()
        await disconnecting
        with pytest.raises(RuntimeError, match="accepted connection is already closed"):
            await connecting

        assert not transport.is_connected
        assert transport._receive_task is None
        assert transport._socket_close_pending is False
        assert transport._disconnect_cleanup_error is None

    async def test_disconnect_preserves_caller_cancellation_while_reaping_receiver(
        self,
    ) -> None:
        ws = FakeSocket()
        transport = TwilioConnectionTransport(ws)
        transport._connected = True
        child_cancelled = asyncio.Event()
        release_child = asyncio.Event()

        async def cancellation_resistant_receiver() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                child_cancelled.set()
                await release_child.wait()

        transport._receive_task = asyncio.create_task(cancellation_resistant_receiver())
        await asyncio.sleep(0)
        disconnecting = asyncio.create_task(transport.disconnect())
        await child_cancelled.wait()
        disconnecting.cancel()
        release_child.set()

        with pytest.raises(asyncio.CancelledError):
            await disconnecting

        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
        assert transport._socket_close_pending is True
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            await transport.connect()

        await transport.disconnect()
        assert ws.closed_with == ()
        assert transport._socket_close_pending is False
        assert transport._disconnect_cleanup_error is None

    async def test_cancelled_socket_close_is_retained_for_disconnect_retry(self) -> None:
        close_started = asyncio.Event()

        class SlowToClose(FakeSocket):
            async def close(self, *args: object) -> None:
                await super().close(*args)
                if self.close_calls == 1:
                    close_started.set()
                    await asyncio.Event().wait()

        ws = SlowToClose()
        transport = TwilioConnectionTransport(ws)
        transport._connected = True
        disconnecting = asyncio.create_task(transport.disconnect())
        await close_started.wait()
        disconnecting.cancel()

        with pytest.raises(asyncio.CancelledError):
            await disconnecting

        assert transport._socket_close_pending is True
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)

        await transport.disconnect()
        assert ws.close_calls == 2
        assert transport._socket_close_pending is False
        assert transport._disconnect_cleanup_error is None

    async def test_failed_socket_close_is_retained_for_disconnect_retry(self) -> None:
        ws = FailsFirstClose()
        transport = TwilioConnectionTransport(ws)
        transport._connected = True

        with pytest.raises(RuntimeError, match="socket close failed"):
            await transport.disconnect()

        assert transport._socket_close_pending is True
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            await transport.connect()

        await transport.disconnect()
        assert ws.close_calls == 2
        assert transport._socket_close_pending is False
        assert transport._disconnect_cleanup_error is None


class TestTwilioCallEventDirection:
    """``OutboundCallStateMachine`` ignores a call that is marked inbound."""

    @staticmethod
    async def _lifecycle_directions(
        custom_parameters: dict[str, str] | None,
    ) -> tuple[list[str | None], list[str | None]]:
        bus = EventBus()
        answered: list[CallAnswered] = []
        ended: list[CallEnded] = []
        bus.subscribe(CallAnswered, answered.append)
        bus.subscribe(CallEnded, ended.append)
        transport = TwilioConnectionTransport(FakeSocket(), event_bus=bus)

        await transport._handle_message(
            twilio_start("MZ1", "CA1", custom_parameters=custom_parameters)
        )
        await transport._handle_message(twilio_stop("MZ1"))
        await transport._drain_emit_tasks()

        assert [event.call_sid for event in answered] == ["CA1"]
        assert [event.call_sid for event in ended] == ["CA1"]
        return (
            [event.direction for event in answered],
            [event.direction for event in ended],
        )

    async def test_outbound_start_frame_marks_both_events_outbound(self) -> None:
        answered, ended = await self._lifecycle_directions({"Direction": "outbound-api"})
        assert answered == ["outbound"]
        assert ended == ["outbound"]

    async def test_inbound_start_frame_still_marks_both_events_inbound(self) -> None:
        answered, ended = await self._lifecycle_directions({"Direction": "inbound"})
        assert answered == ["inbound"]
        assert ended == ["inbound"]

    async def test_start_frame_without_direction_defaults_to_inbound(self) -> None:
        answered, ended = await self._lifecycle_directions(None)
        assert answered == ["inbound"]
        assert ended == ["inbound"]

    async def test_unknown_direction_leaves_both_events_unmarked(self) -> None:
        answered, ended = await self._lifecycle_directions({"Direction": "sip-refer"})
        assert answered == [None]
        assert ended == [None]


class TestTwilioStreamLifecycleRaces:
    async def test_server_transport_stale_finally_does_not_tear_down_replacement(
        self,
    ) -> None:
        bus = EventBus()
        ended: list[str] = []
        bus.subscribe(CallEnded, lambda event: ended.append(event.call_sid))
        transport = TwilioTransport(event_bus=bus)

        old_ws = FakeSocket()
        new_ws = FakeSocket()

        old_task = asyncio.create_task(transport._handle_connection(old_ws))  # type: ignore[arg-type]
        await asyncio.wait_for(old_ws.entered.wait(), timeout=1.0)

        # Establish an active stream so ``send_audio`` actually attempts a send.
        await transport._handle_message(twilio_start("STREAM1", "CALL1"))

        # ``send_audio`` notices the closed socket, emits the dead call's
        # ``CallEnded`` while it still owns the slot, then clears it, letting a
        # replacement connection be accepted before the stale ``finally`` runs.
        old_ws.fail_sends = True
        assert await transport.send_audio(make_chunk()) is False
        assert transport._ws is None
        assert ended == ["CALL1"]

        new_task = asyncio.create_task(transport._handle_connection(new_ws))  # type: ignore[arg-type]
        await asyncio.wait_for(new_ws.entered.wait(), timeout=1.0)
        assert transport._ws is new_ws
        await transport._handle_message(twilio_start("STREAM2", "CALL2"))

        # Now let the stale old handler's ``finally`` run.
        old_ws.release.set()
        await asyncio.wait_for(old_task, timeout=1.0)
        await transport._drain_emit_tasks()

        # The replacement must survive: the stale finally must not null ``_ws``,
        # wipe the new stream, emit a spurious CallEnded for the replacement
        # call, or poison the queue.
        assert transport._ws is new_ws
        assert transport.stream_sid == "STREAM2"
        assert transport.call_sid == "CALL2"
        assert ended == ["CALL1"]
        assert transport._in_queue.empty()

        new_ws.release.set()
        await asyncio.wait_for(new_task, timeout=1.0)

    async def test_replacement_survives_a_reconnect_during_the_call_ended_emit(
        self,
    ) -> None:
        bus = EventBus()
        ended: list[str] = []
        reconnect_done = asyncio.Event()
        old_ws = FakeSocket()
        new_ws = FakeSocket()
        transport = TwilioTransport(event_bus=bus)

        async def _slow_call_ended(event: CallEnded) -> None:
            ended.append(event.call_sid)
            if reconnect_done.is_set():
                return
            # Stand in for a handler doing network I/O: the carrier reconnects
            # and completes its ``start`` frame while we are suspended here.
            transport._ws = new_ws  # type: ignore[assignment]
            await transport._handle_message(twilio_start("STREAM2", "CALL2"))
            reconnect_done.set()

        bus.subscribe(CallEnded, _slow_call_ended)

        old_task = asyncio.create_task(transport._handle_connection(old_ws))  # type: ignore[arg-type]
        await asyncio.wait_for(old_ws.entered.wait(), timeout=1.0)
        await transport._handle_message(twilio_start("STREAM1", "CALL1"))

        # End the old receive loop; its finalizer emits CallEnded for CALL1,
        # and the replacement lands inside that emit.
        old_ws.release.set()
        await asyncio.wait_for(old_task, timeout=1.0)
        await transport._drain_emit_tasks()
        assert reconnect_done.is_set(), "the race window was not exercised"

        # The replacement's state must be intact and unpoisoned.
        assert transport._ws is new_ws
        assert transport.stream_sid == "STREAM2"
        assert transport.call_sid == "CALL2"
        assert transport._in_queue.empty(), "a phantom sentinel was enqueued"
        assert ended == ["CALL1"]

        # ...and the replacement still carries audio.
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)
        for _ in range(4):
            await transport._handle_message(twilio_media(mulaw_data, "STREAM2"))
        assert transport._in_queue.get_nowait() is not None

        # The replacement socket was installed directly (no handler task), so
        # there is nothing to await here.
        new_ws.release.set()

    async def test_handle_stop_does_not_clear_a_replacement_claimed_mid_emit(
        self,
    ) -> None:
        bus = EventBus()
        ended: list[str] = []
        reconnect_done = asyncio.Event()
        transport = TwilioTransport(event_bus=bus)

        async def _slow_call_ended(event: CallEnded) -> None:
            ended.append(event.call_sid)
            if reconnect_done.is_set():
                return
            # Stand in for a handler doing network I/O: the carrier
            # reconnects and completes its ``start`` frame for a new call
            # while we are suspended here, inside _handle_stop's emit.
            await transport._handle_message(twilio_start("STREAM2", "CALL2"))
            reconnect_done.set()

        bus.subscribe(CallEnded, _slow_call_ended)

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        assert transport.stream_sid == "STREAM1"

        # STREAM1 is still active when this is sent, so the pre-await
        # staleness check in _handle_stop passes; the reconnect only lands
        # later, inside the awaited _emit_call_ended_once().
        await transport._handle_message(twilio_stop(stream_sid="STREAM1"))
        await transport._drain_emit_tasks()
        assert reconnect_done.is_set(), "the race window was not exercised"

        # The replacement's state must be intact and unpoisoned.
        assert transport.stream_sid == "STREAM2"
        assert transport.call_sid == "CALL2"
        assert transport._in_queue.empty(), "a phantom sentinel was enqueued"
        assert ended == ["CALL1"]

        # ...and the replacement still carries audio.
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)
        for _ in range(4):
            await transport._handle_message(twilio_media(mulaw_data, "STREAM2"))
        assert transport._in_queue.get_nowait() is not None

    async def test_send_error_does_not_clear_a_replacement_claimed_mid_emit(
        self,
    ) -> None:
        bus = EventBus()
        reconnect_done = asyncio.Event()
        old_ws = FakeSocket()
        new_ws = FakeSocket()
        transport = TwilioTransport(event_bus=bus)

        async def _slow_call_ended(event: CallEnded) -> None:
            if reconnect_done.is_set():
                return
            transport._ws = new_ws  # type: ignore[assignment]
            await transport._handle_message(twilio_start("STREAM2", "CALL2"))
            reconnect_done.set()

        bus.subscribe(CallEnded, _slow_call_ended)

        transport._ws = old_ws  # type: ignore[assignment]
        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        old_ws.fail_sends = True

        assert await transport.send_audio(make_chunk()) is False
        await transport._drain_emit_tasks()
        assert reconnect_done.is_set(), "the race window was not exercised"

        assert transport._ws is new_ws
        assert transport.stream_sid == "STREAM2"
        assert transport.has_client is True

    async def test_server_transport_ignores_stale_stop_and_media_after_new_start(
        self,
    ) -> None:
        event_bus = EventBus()
        ended: list[str] = []
        event_bus.subscribe(CallEnded, lambda event: ended.append(event.call_sid))
        transport = TwilioTransport(event_bus=event_bus)
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(twilio_start("STREAM2", "CALL2"))
        await transport._handle_message(twilio_media(mulaw_data, "STREAM1"))
        await transport._handle_message(twilio_stop(stream_sid="STREAM1"))

        assert transport.stream_sid == "STREAM2"
        assert transport.call_sid == "CALL2"
        assert transport._in_queue.empty()
        assert ended == []

        for _ in range(4):
            await transport._handle_message(twilio_media(mulaw_data, "STREAM2"))
        chunk = transport._in_queue.get_nowait()
        assert chunk is not None
        assert chunk.format.sample_rate == 16000

        await transport._handle_message(twilio_stop(stream_sid="STREAM2"))

        assert transport.stream_sid is None
        assert transport.call_sid is None
        assert ended == ["CALL2"]


class TestTwilioSendAudioConnectionClosed:
    """A transport forgets its client when a send finds the socket closed."""

    class _ClosedWS:
        async def send(self, _message):
            raise websockets.exceptions.ConnectionClosed(None, None)

        async def close(self):
            return None

    async def test_server_variant_clears_state_on_connection_closed(self):
        config = TwilioTransportConfig(host="127.0.0.1", port=0)
        transport = TwilioTransport(config)
        transport._ws = self._ClosedWS()
        transport._stream_sid = "STREAM1"
        transport._client_connected.set()

        delivered = await transport.send_audio(make_chunk(640, sample_rate=16000))

        assert delivered is False
        # Stale live-client state is cleared so has_client/is_connected stop
        # reporting a live peer after the socket drops.
        assert transport._ws is None
        assert transport.stream_sid is None
        assert not transport.has_client
        assert not transport._client_connected.is_set()

    async def test_server_variant_mark_raises_and_clears_state_on_connection_closed(
        self,
    ):
        config = TwilioTransportConfig(host="127.0.0.1", port=0)
        transport = TwilioTransport(config)
        transport._ws = self._ClosedWS()
        transport._stream_sid = "STREAM1"
        transport._client_connected.set()

        with pytest.raises(RuntimeError, match="disconnected"):
            await transport.send_playback_mark("unit_mark")

        assert transport._ws is None
        assert transport.stream_sid is None
        assert not transport.has_client
        assert not transport._client_connected.is_set()

    async def test_connection_variant_clears_state_on_connection_closed(self):
        transport = TwilioConnectionTransport(self._ClosedWS())
        transport._stream_sid = "STREAM1"
        transport._connected = True
        transport._client_connected.set()

        delivered = await transport.send_audio(make_chunk(640, sample_rate=16000))

        assert delivered is False
        assert transport.stream_sid is None
        assert not transport.is_connected
        assert not transport._client_connected.is_set()

    async def test_connection_variant_mark_raises_and_clears_state_on_connection_closed(
        self,
    ):
        transport = TwilioConnectionTransport(self._ClosedWS())
        transport._stream_sid = "STREAM1"
        transport._connected = True
        transport._client_connected.set()

        with pytest.raises(RuntimeError, match="disconnected"):
            await transport.send_playback_mark("unit_mark")

        assert transport.stream_sid is None
        assert not transport.is_connected
        assert not transport._client_connected.is_set()


@pytest.mark.integration_socket
class TestTwilioConnectionOverARealSocket(_UsesPytestTcpPortFactory):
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
