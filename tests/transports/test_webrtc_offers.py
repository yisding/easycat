"""A browser sends an offer, and later another one that replaces its peer."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from easycat._internal.task_scope import RuntimeScope, RuntimeSupervisor
from easycat.transports.webrtc import ICEServer, WebRTCTransport, WebRTCTransportConfig

from ._webrtc_fakes import (
    _HAS_WEBRTC_DEPS,
    _FakeAudioFrame,
    _FakeAuthorizedOfferRequest,
    _FakeInboundTrack,
    _FakeOfferRequest,
    _FakeRTCPeerConnection,
    _FakeSessionDescription,
    _FakeWeb,
    _install_fake_webrtc_modules,
    _UsesPytestTcpPortFactory,
)
from .conftest import make_chunk


class TestOffer:
    async def test_repeated_offer_keeps_active_receive_audio_on_same_queue(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        original_queue = transport._in_queue

        audio_iter = transport.receive_audio()
        pending = asyncio.create_task(anext(audio_iter))
        await asyncio.sleep(0)
        assert not pending.done()

        first_response = await transport._handle_offer(_FakeOfferRequest())
        second_response = await transport._handle_offer(_FakeOfferRequest())

        assert first_response.status == 200
        assert second_response.status == 200
        assert transport._in_queue is original_queue
        await asyncio.sleep(0)
        assert not pending.done()

        new_chunk = make_chunk(8)
        transport._enqueue_chunk(new_chunk, context="test")
        received = await asyncio.wait_for(pending, timeout=1.0)
        assert received is new_chunk
        await audio_iter.aclose()

    async def test_the_log_says_why_a_caller_waited_for_a_stun_server(self, monkeypatch, caplog):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        assert (await transport._handle_offer(_FakeOfferRequest())).status == 200
        assert "STUN" not in caplog.text

        monkeypatch.setattr("easycat.transports.webrtc._SLOW_ANSWER_S", 0.0)
        assert (await transport._handle_offer(_FakeOfferRequest())).status == 200
        assert "turn them off with ice_servers=[]" in caplog.text

    async def test_repeated_offer_drains_stale_audio_without_replacing_queue(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        first_response = await transport._handle_offer(_FakeOfferRequest())
        assert first_response.status == 200

        original_queue = transport._in_queue
        stale_chunk = make_chunk(8)
        transport._enqueue_chunk(stale_chunk, context="test")
        transport._enqueue_sentinel()

        second_response = await transport._handle_offer(_FakeOfferRequest())

        assert second_response.status == 200
        assert transport._in_queue is original_queue
        assert transport._in_queue.empty()

        new_chunk = make_chunk(10)
        transport._enqueue_chunk(new_chunk, context="test")
        audio_iter = transport.receive_audio()
        received = await asyncio.wait_for(anext(audio_iter), timeout=1.0)
        assert received is new_chunk
        await audio_iter.aclose()

    async def test_repeated_offer_closes_previous_outbound_source(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Peer replacement must retire the old outbound source via aclose():
        ``disconnect()`` only closes the *current* source, so a delivery worker
        owned by the replaced source would otherwise survive indefinitely."""
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        first_response = await transport._handle_offer(_FakeOfferRequest())
        assert first_response.status == 200
        first_outbound = transport._outbound

        closed = asyncio.Event()
        close_calls = 0
        original_aclose = first_outbound.aclose

        async def _tracking_aclose() -> None:
            nonlocal close_calls
            close_calls += 1
            closed.set()
            await original_aclose()

        monkeypatch.setattr(first_outbound, "aclose", _tracking_aclose)

        second_response = await transport._handle_offer(_FakeOfferRequest())
        assert second_response.status == 200
        assert transport._outbound is not first_outbound
        assert closed.is_set()
        assert close_calls == 1

    async def test_disconnected_then_failed_counts_one_peer_drop(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        record_disconnect = Mock()
        transport._record_transport_disconnect = record_disconnect  # type: ignore[method-assign]

        assert (await transport._handle_offer(_FakeOfferRequest())).status == 200
        pc = _FakeRTCPeerConnection.instances[0]

        pc.connectionState = "disconnected"
        await pc._handlers["connectionstatechange"]()
        pc.connectionState = "failed"
        await pc._handlers["connectionstatechange"]()

        record_disconnect.assert_called_once_with("webrtc peer disconnected")

        # A genuine recovery followed by another drop is a distinct incident.
        pc.connectionState = "connected"
        await pc._handlers["connectionstatechange"]()
        pc.connectionState = "disconnected"
        await pc._handlers["connectionstatechange"]()
        assert record_disconnect.call_count == 2

    async def test_failed_replacement_offer_keeps_existing_peer_and_receiver(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        first_response = await transport._handle_offer(_FakeOfferRequest())
        assert first_response.status == 200
        first_pc = _FakeRTCPeerConnection.instances[0]
        first_peer = transport._peer_epoch.capture()

        audio_iter = transport.receive_audio()
        pending = asyncio.create_task(anext(audio_iter))
        await asyncio.sleep(0)
        assert not pending.done()

        async def _boom(self) -> _FakeSessionDescription:
            raise RuntimeError("sdp boom")

        monkeypatch.setattr(_FakeRTCPeerConnection, "createAnswer", _boom)

        failed_response = await transport._handle_offer(_FakeOfferRequest())

        assert failed_response.status == 400
        assert first_peer.guard()
        assert first_peer.value is first_pc
        assert transport._pc is first_pc
        assert not first_pc.closed
        assert _FakeRTCPeerConnection.instances[1].closed
        await asyncio.sleep(0)
        assert not pending.done()

        new_chunk = make_chunk(12)
        transport._enqueue_chunk(new_chunk, context="test")
        received = await asyncio.wait_for(pending, timeout=1.0)
        assert received is new_chunk
        await audio_iter.aclose()

    async def test_failed_offer_retains_peer_when_close_fails_and_disconnect_retries(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        async def fail_negotiation(self: _FakeRTCPeerConnection) -> _FakeSessionDescription:
            raise RuntimeError("sdp boom")

        close_calls = 0
        original_close = _FakeRTCPeerConnection.close

        async def fail_first_close(self: _FakeRTCPeerConnection) -> None:
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                raise RuntimeError("candidate close failed")
            await original_close(self)

        monkeypatch.setattr(_FakeRTCPeerConnection, "createAnswer", fail_negotiation)
        monkeypatch.setattr(_FakeRTCPeerConnection, "close", fail_first_close)

        with pytest.raises(RuntimeError, match="sdp boom") as exc_info:
            await transport._handle_offer(_FakeOfferRequest())

        candidate = _FakeRTCPeerConnection.instances[0]
        assert isinstance(exc_info.value.__cause__, RuntimeError)
        assert "candidate close failed" in str(exc_info.value.__cause__)
        assert transport._pending_peer_cleanup is candidate
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
        assert transport._connected is False
        assert (await transport._handle_offer(_FakeOfferRequest())).status == 503

        await transport.disconnect()

        assert close_calls == 2
        assert candidate.closed is True
        assert transport._pending_peer_cleanup is None
        assert transport._disconnect_cleanup_error is None

    async def test_cancelled_offer_closes_unpublished_candidate_peer(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        remote_description_started = asyncio.Event()

        async def block_remote_description(
            self: _FakeRTCPeerConnection,
            _offer: _FakeSessionDescription,
        ) -> None:
            remote_description_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(
            _FakeRTCPeerConnection,
            "setRemoteDescription",
            block_remote_description,
        )
        handling = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
        await remote_description_started.wait()
        handling.cancel()

        with pytest.raises(asyncio.CancelledError):
            await handling

        assert len(_FakeRTCPeerConnection.instances) == 1
        assert _FakeRTCPeerConnection.instances[0].closed is True
        assert transport._pc is None
        assert transport._peer_epoch.generation == 0
        assert transport._peer_epoch.capture().value is None

    async def test_unpublished_peer_close_settles_before_repeated_cancellation(self) -> None:
        transport = WebRTCTransport()
        close_entered = asyncio.Event()
        release_close = asyncio.Event()

        async def block_close() -> None:
            close_entered.set()
            await release_close.wait()

        pc = SimpleNamespace(close=AsyncMock(side_effect=block_close))
        closing = asyncio.create_task(transport._close_unpublished_peer(pc))
        await close_entered.wait()
        for _ in range(2):
            closing.cancel()
            await asyncio.sleep(0)
        release_close.set()

        with pytest.raises(asyncio.CancelledError):
            await closing

        pc.close.assert_awaited_once()
        assert transport._pending_peer_cleanup is None

    async def test_cancelled_replacement_retirement_closes_candidate_and_is_retryable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        assert (await transport._handle_offer(_FakeOfferRequest())).status == 200
        first_peer = transport._peer_epoch.capture()
        old_outbound = transport._outbound
        original_aclose = old_outbound.aclose
        retirement_started = asyncio.Event()

        async def blocking_aclose() -> None:
            retirement_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(old_outbound, "aclose", blocking_aclose)
        handling = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
        await retirement_started.wait()
        candidate = _FakeRTCPeerConnection.instances[-1]
        handling.cancel()

        with pytest.raises(asyncio.CancelledError):
            await handling

        assert candidate.closed is True
        assert not first_peer.guard()
        assert transport._peer_epoch.capture().value is None
        assert transport._pc is None
        assert transport._connected is False
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)

        monkeypatch.setattr(old_outbound, "aclose", original_aclose)
        await transport.disconnect()
        assert transport._disconnect_cleanup_error is None

    async def test_failed_replacement_retirement_closes_candidate_and_blocks_offers(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        assert (await transport._handle_offer(_FakeOfferRequest())).status == 200
        first_peer = transport._peer_epoch.capture()
        old_outbound = transport._outbound
        original_aclose = old_outbound.aclose
        close_calls = 0

        async def fail_once() -> None:
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                raise RuntimeError("old outbound cleanup failed")
            await original_aclose()

        monkeypatch.setattr(old_outbound, "aclose", fail_once)

        with pytest.raises(RuntimeError, match="old outbound cleanup failed"):
            await transport._handle_offer(_FakeOfferRequest())

        candidate = _FakeRTCPeerConnection.instances[-1]
        assert candidate.closed is True
        assert not first_peer.guard()
        assert transport._peer_epoch.capture().value is None
        assert transport._connected is False
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
        assert (await transport._handle_offer(_FakeOfferRequest())).status == 503

        await transport.disconnect()
        assert close_calls == 2
        assert transport._disconnect_cleanup_error is None

    async def test_track_event_during_set_remote_description_starts_consumer(self, monkeypatch):
        # aiortc fires the synchronous ``track`` event during
        # setRemoteDescription, before the offer handler commits the new peer
        # peer. A successful offer must still start ``_consume_task`` and
        # forward the captured track's frames to receive_audio().
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        # Frame already at the pipeline target rate (16 kHz mono) so the consume
        # path forwards the raw PCM without resampling/downmixing.
        target_rate = transport._config.audio_format.sample_rate
        frame_pcm = bytes(range(40))
        inbound = _FakeInboundTrack(frames=[_FakeAudioFrame(frame_pcm, sample_rate=target_rate)])
        _FakeRTCPeerConnection.next_inbound_track = inbound

        audio_iter = transport.receive_audio()
        pending = asyncio.create_task(anext(audio_iter))
        await asyncio.sleep(0)
        assert not pending.done()

        response = await transport._handle_offer(_FakeOfferRequest())
        assert response.status == 200

        # The deferred consumer must be created and running post-commit.
        assert transport._consume_task is not None
        assert not transport._consume_task.done()
        assert transport._receive_tasks.owns_root
        root = RuntimeScope.create_root(
            name="session",
            root_id="test-root:webrtc-receive",
            supervisor=RuntimeSupervisor(capacity=1),
            survivor_capacity=1,
        )
        transport.set_runtime_scope(root, name="transport-runtime")
        assert root.tasks("webrtc_receive") == (transport._consume_task,)
        assert "transport-receive" in root.cohorts(force=False)
        # The ``ended`` handler must be registered on the captured track.
        assert "ended" in inbound._handlers

        # The frame the track delivered must reach receive_audio().
        received = await asyncio.wait_for(pending, timeout=1.0)
        assert received.data == frame_pcm
        assert received.format == transport._config.audio_format

        await audio_iter.aclose()
        await transport.disconnect()
        assert not root.tasks("webrtc_receive")

    async def test_replacing_connected_peer_clears_wait_for_client(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        first_response = await transport._handle_offer(_FakeOfferRequest())
        assert first_response.status == 200
        first_pc = _FakeRTCPeerConnection.instances[0]
        first_pc.connectionState = "connected"
        first_connected = first_pc._handlers["connectionstatechange"]()
        if asyncio.iscoroutine(first_connected):
            await first_connected
        assert transport.has_client
        assert transport._client_connected.is_set()

        second_response = await transport._handle_offer(_FakeOfferRequest())

        assert second_response.status == 200
        assert first_pc.closed
        assert not transport.has_client
        assert not transport._client_connected.is_set()

        second_pc = _FakeRTCPeerConnection.instances[1]
        second_pc.connectionState = "connected"
        second_connected = second_pc._handlers["connectionstatechange"]()
        if asyncio.iscoroutine(second_connected):
            await second_connected
        assert transport.has_client
        assert transport._client_connected.is_set()


class TestDisconnectDuringAnOffer:
    async def test_disconnect_does_not_hold_offer_lock_during_http_cleanup(self):
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        offer_task: asyncio.Task[object] | None = None

        class _OfferDuringStopSite:
            async def stop(self) -> None:
                nonlocal offer_task
                offer_task = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
                await asyncio.sleep(0)

        class _CleanupWaitsForHandlersRunner:
            async def cleanup(self) -> None:
                assert offer_task is not None
                response = await asyncio.wait_for(offer_task, timeout=1.0)
                assert response.status == 503

        transport._site = _OfferDuringStopSite()
        transport._runner = _CleanupWaitsForHandlersRunner()

        await asyncio.wait_for(transport.disconnect(), timeout=1.0)

        assert transport._site is None
        assert transport._runner is None
        assert offer_task is not None
        assert offer_task.done()

    async def test_disconnect_cancels_active_offer_before_waiting_for_offer_lock(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        body_read_started = asyncio.Event()
        body_read_cancelled = asyncio.Event()

        class _StalledOfferRequest:
            async def json(self) -> object:
                body_read_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    body_read_cancelled.set()
                    raise

        active_offer = asyncio.create_task(transport._handle_offer(_StalledOfferRequest()))
        await body_read_started.wait()
        queued_offer = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
        await asyncio.sleep(0)
        assert not queued_offer.done()

        await asyncio.wait_for(transport.disconnect(), timeout=1.0)

        assert active_offer.cancelled()
        assert body_read_cancelled.is_set()
        queued_response = await asyncio.wait_for(queued_offer, timeout=1.0)
        assert queued_response.status == 503
        assert transport._active_offer_task is None
        assert not transport._offer_lock.locked()
        assert transport._connected is False

    async def test_disconnect_bounds_uncooperative_offer_and_allows_retry(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat.transports.webrtc as webrtc_module

        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        offer_started = asyncio.Event()
        offer_cancelled = asyncio.Event()
        release_offer = asyncio.Event()
        runner = SimpleNamespace(cleanup=AsyncMock())
        transport._runner = runner
        monkeypatch.setattr(webrtc_module, "_OFFER_CANCEL_DRAIN_TIMEOUT_S", 0.01)

        async def permanently_resistant_offer(_request: object) -> object:
            offer_started.set()
            while not release_offer.is_set():
                try:
                    await release_offer.wait()
                except asyncio.CancelledError:
                    offer_cancelled.set()
            return object()

        monkeypatch.setattr(transport, "_handle_offer_locked", permanently_resistant_offer)
        active_offer = asyncio.create_task(transport._handle_offer(object()))
        await offer_started.wait()
        queued_offer = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
        await asyncio.sleep(0)

        with pytest.raises(TimeoutError, match="offer handler did not stop"):
            await asyncio.wait_for(transport.disconnect(), timeout=0.25)

        assert offer_cancelled.is_set()
        assert queued_offer.cancelled()
        assert (await transport._handle_offer(_FakeOfferRequest())).status == 503
        runner.cleanup.assert_not_awaited()
        assert isinstance(transport._disconnect_cleanup_error, TimeoutError)

        release_offer.set()
        await active_offer
        await transport.disconnect()

        runner.cleanup.assert_awaited_once()
        assert transport._disconnect_cleanup_error is None

    async def test_disconnect_discards_candidate_when_sdp_await_consumes_cancellation(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        negotiation_started = asyncio.Event()

        async def cancellation_resistant_remote_description(
            self: _FakeRTCPeerConnection,
            _offer: _FakeSessionDescription,
        ) -> None:
            negotiation_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return

        monkeypatch.setattr(
            _FakeRTCPeerConnection,
            "setRemoteDescription",
            cancellation_resistant_remote_description,
        )
        active_offer = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
        await negotiation_started.wait()

        await asyncio.wait_for(transport.disconnect(), timeout=1.0)

        response = active_offer.result()
        assert response.status == 503
        assert len(_FakeRTCPeerConnection.instances) == 1
        assert _FakeRTCPeerConnection.instances[0].closed is True
        assert transport._pc is None
        assert transport._pending_peer_cleanup is None

    async def test_disconnect_discards_candidate_when_retirement_consumes_cancellation(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)

        assert (await transport._handle_offer(_FakeOfferRequest())).status == 200
        old_peer = _FakeRTCPeerConnection.instances[0]
        retirement_started = asyncio.Event()

        async def cancellation_resistant_close() -> None:
            retirement_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                old_peer.closed = True
                old_peer.connectionState = "closed"

        monkeypatch.setattr(old_peer, "close", cancellation_resistant_close)
        replacement = asyncio.create_task(transport._handle_offer(_FakeOfferRequest()))
        await retirement_started.wait()

        await asyncio.wait_for(transport.disconnect(), timeout=1.0)

        response = replacement.result()
        candidate = _FakeRTCPeerConnection.instances[1]
        assert response.status == 503
        assert candidate.closed is True
        assert transport._pc is None
        assert transport._peer_epoch.capture().value is None

    async def test_disconnect_from_active_offer_fails_instead_of_self_deadlocking(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        transport = WebRTCTransport()
        transport._connected = True

        async def disconnect_from_offer(_request: object) -> object:
            await transport.disconnect()
            raise AssertionError("disconnect should reject offer-task reentrancy")

        monkeypatch.setattr(transport, "_handle_offer_locked", disconnect_from_offer)

        with pytest.raises(RuntimeError, match="cannot run from the active offer handler"):
            await asyncio.wait_for(transport._handle_offer(object()), timeout=1.0)

        assert transport._connected is True
        assert transport._active_offer_task is None
        assert not transport._offer_lock.locked()

    async def test_cancelled_disconnect_reaps_active_offer_and_remains_retryable(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        transport = WebRTCTransport()
        transport._connected = True
        offer_cancelled = asyncio.Event()
        release_offer = asyncio.Event()

        async def cancellation_resistant_offer(_request: object) -> object:
            while not release_offer.is_set():
                try:
                    await release_offer.wait()
                except asyncio.CancelledError:
                    offer_cancelled.set()
            return object()

        monkeypatch.setattr(transport, "_handle_offer_locked", cancellation_resistant_offer)
        active_offer = asyncio.create_task(transport._handle_offer(object()))
        await asyncio.sleep(0)

        disconnecting = asyncio.create_task(transport.disconnect())
        await offer_cancelled.wait()
        disconnecting.cancel()
        release_offer.set()

        with pytest.raises(asyncio.CancelledError):
            await disconnecting

        assert active_offer.done()
        assert transport._active_offer_task is None
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)

        await transport.disconnect()

        assert transport._disconnect_cleanup_error is None


@pytest.mark.integration_socket
@pytest.mark.skipif(not _HAS_WEBRTC_DEPS, reason="aiortc/aiohttp not installed")
class TestOfferOverHttp(_UsesPytestTcpPortFactory):
    async def test_offer_without_valid_sdp_returns_error(self):
        import aiohttp

        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port)
        transport = WebRTCTransport(config)
        await transport.connect()

        async with aiohttp.ClientSession() as session:
            # Send invalid JSON.
            async with session.post(
                f"http://127.0.0.1:{port}/offer",
                data="not json",
                headers={"Content-Type": "application/json"},
            ) as resp:
                assert resp.status == 400

            # Send valid JSON but invalid schema.
            for body in (
                {"type": "answer", "sdp": "dummy"},
                {"type": "offer", "sdp": ""},
                {"type": "offer", "sdp": "  \n"},
                {"type": "offer", "sdp": 7},
                {"type": "offer"},
                ["not", "an", "object"],
            ):
                async with session.post(f"http://127.0.0.1:{port}/offer", json=body) as resp:
                    assert resp.status == 400, body
                    assert "non-empty 'sdp'" in (await resp.json())["error"]

        await transport.disconnect()

    async def test_offer_uses_full_ice_credentials_for_server_peer(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        servers = [
            ICEServer(
                urls=["turn:turn.example.com:3478"],
                username="user",
                credential="pass",
            ),
            ICEServer(urls=["turn:anonymous.example.com:3478"]),
        ]
        transport = WebRTCTransport(WebRTCTransportConfig(ice_servers=servers))
        transport._prepare_external_signaling(_FakeWeb)

        response = await transport._handle_offer(_FakeOfferRequest())

        assert response.status == 200
        pc = _FakeRTCPeerConnection.instances[0]
        assert pc.config.iceServers[0].kwargs == {
            "urls": ["turn:turn.example.com:3478"],
            "username": "user",
            "credential": "pass",
        }
        assert pc.config.iceServers[1].kwargs == {"urls": ["turn:anonymous.example.com:3478"]}


@pytest.mark.parametrize(
    ("request_", "status"),
    [
        (_FakeOfferRequest(), 401),
        (_FakeAuthorizedOfferRequest("wrong"), 401),
        (_FakeAuthorizedOfferRequest("sekrit"), 200),
    ],
    ids=["no token", "wrong token", "token"],
)
async def test_an_offer_needs_the_token(
    monkeypatch: pytest.MonkeyPatch, request_: _FakeOfferRequest, status: int
) -> None:
    _install_fake_webrtc_modules(monkeypatch)
    transport = WebRTCTransport(WebRTCTransportConfig(auth_token="sekrit"))
    transport._prepare_external_signaling(_FakeWeb)

    response = await transport._handle_offer(request_)

    assert response.status == status
