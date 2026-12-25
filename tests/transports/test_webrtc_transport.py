"""``WebRTCTransport`` connects, serves its page, receives audio, and disconnects."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from easycat.audio.format import AudioChunk
from easycat.events import EventBus, TransportDegraded
from easycat.transports.webrtc import (
    _DEGRADED_INBOUND_CONSUME_ERROR,
    _DEGRADED_NEGOTIATION_FAILED,
    _DEGRADED_OUTBOUND_QUEUE_FULL,
    ICEServer,
    WebRTCTransport,
    WebRTCTransportConfig,
)

from ._webrtc_fakes import (
    _HAS_WEBRTC_DEPS,
    _fake_aiohttp_web,
    _FakeOfferRequest,
    _FakeRTCPeerConnection,
    _FakeWeb,
    _install_fake_webrtc_modules,
    _UsesPytestTcpPortFactory,
)
from .conftest import make_chunk


class TestSignalingServerOfOneTransport:
    async def test_disconnect_cleanup_failures_are_best_effort_and_retryable(self):
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        pc = SimpleNamespace(
            close=AsyncMock(side_effect=[RuntimeError("peer close failed"), None])
        )
        site = SimpleNamespace(
            stop=AsyncMock(side_effect=[RuntimeError("site stop failed"), None])
        )
        runner = SimpleNamespace(cleanup=AsyncMock())
        transport._pc = pc
        transport._site = site
        transport._runner = runner
        transport._outbound_track = object()

        with pytest.raises(RuntimeError, match="peer close failed"):
            await transport.disconnect()

        # The first error wins, but later cleanup stages still run. Only the
        # resources whose cleanup failed remain reachable for a retry.
        pc.close.assert_awaited_once()
        site.stop.assert_awaited_once()
        runner.cleanup.assert_awaited_once()
        assert transport._pc is pc
        assert transport._site is site
        assert transport._runner is None
        assert transport._connected is False
        assert transport._outbound_track is None
        assert transport._peer_closed.is_set()
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            await transport.connect()

        await transport.disconnect()

        assert pc.close.await_count == 2
        assert site.stop.await_count == 2
        runner.cleanup.assert_awaited_once()
        assert transport._pc is None
        assert transport._site is None
        assert transport._runner is None
        assert transport._disconnect_cleanup_error is None

    async def test_cancelled_connect_rolls_back_partial_signaling_stack(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat.transports.webrtc as webrtc_module

        start_entered = asyncio.Event()

        async def block_start() -> None:
            start_entered.set()
            await asyncio.Event().wait()

        router = SimpleNamespace(
            add_post=Mock(),
            add_get=Mock(),
            add_options=Mock(),
            add_static=Mock(),
        )
        app = SimpleNamespace(router=router)
        runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())
        site = SimpleNamespace(
            start=AsyncMock(side_effect=block_start),
            stop=AsyncMock(),
        )
        web = SimpleNamespace(
            Application=Mock(return_value=app),
            AppRunner=Mock(return_value=runner),
            TCPSite=Mock(return_value=site),
        )
        monkeypatch.setattr(webrtc_module, "require_module", lambda *_a, **_kw: web)
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))

        connecting = asyncio.create_task(transport.connect())
        await start_entered.wait()
        connecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connecting

        site.stop.assert_awaited_once()
        runner.cleanup.assert_awaited_once()
        assert transport._connected is False
        assert transport._site is None
        assert transport._runner is None
        assert transport._disconnect_cleanup_error is None

    async def test_connect_authorizes_the_backend_capability(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat._internal.auth as auth_module
        import easycat.transports.webrtc as webrtc_module

        web, runner, _site = _fake_aiohttp_web()
        monkeypatch.setattr(webrtc_module, "require_module", lambda *_a, **_kw: web)
        error = RuntimeError("rejected at backend capability")
        guard_calls = 0

        def guard(*_args: object, **_kwargs: object) -> None:
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls == 2:
                raise error

        monkeypatch.setattr(webrtc_module, "enforce_bind_guard", guard)
        monkeypatch.setattr(auth_module, "enforce_bind_guard", guard)
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))

        with pytest.raises(RuntimeError, match="rejected at backend capability") as exc_info:
            await transport.connect()

        assert exc_info.value is error
        assert guard_calls == 2
        runner.setup.assert_awaited_once()
        web.TCPSite.assert_not_called()
        runner.cleanup.assert_awaited_once()
        assert transport._site is None
        assert transport._runner is None
        assert transport._connected is False

    async def test_connect_public_without_token_uses_shared_guard(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat.transports.webrtc as webrtc_module

        require_backend = Mock()
        monkeypatch.setattr(webrtc_module, "require_module", require_backend)
        transport = WebRTCTransport(WebRTCTransportConfig(host="0.0.0.0", static_dir=None))

        with pytest.raises(ValueError) as exc_info:
            await transport.connect()

        assert "auth_token" in str(exc_info.value)
        assert "non-loopback" in str(exc_info.value)
        require_backend.assert_not_called()

    async def test_connect_preserves_exact_backend_exception_and_partial_site(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat.transports.webrtc as webrtc_module

        error = RuntimeError("site bind failed")
        web, runner, site = _fake_aiohttp_web(start_error=error)
        monkeypatch.setattr(webrtc_module, "require_module", lambda *_a, **_kw: web)
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))

        with pytest.raises(RuntimeError, match="site bind failed") as exc_info:
            await transport.connect()

        assert exc_info.value is error
        site.start.assert_awaited_once()
        site.stop.assert_awaited_once()
        runner.cleanup.assert_awaited_once()
        assert transport._site is None
        assert transport._runner is None
        assert transport._connected is False

    @pytest.mark.parametrize("cancel_count", [1, 2])
    async def test_connect_rollback_preserves_new_caller_cancellation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        cancel_count: int,
    ) -> None:
        import easycat.transports.webrtc as webrtc_module

        startup_error = RuntimeError("setup failed")
        cleanup_entered = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def block_cleanup() -> None:
            cleanup_entered.set()
            await release_cleanup.wait()

        router = SimpleNamespace(
            add_post=Mock(),
            add_get=Mock(),
            add_options=Mock(),
            add_static=Mock(),
        )
        app = SimpleNamespace(router=router)
        runner = SimpleNamespace(
            setup=AsyncMock(side_effect=startup_error),
            cleanup=AsyncMock(side_effect=block_cleanup),
        )
        web = SimpleNamespace(
            Application=Mock(return_value=app),
            AppRunner=Mock(return_value=runner),
            TCPSite=Mock(),
        )
        monkeypatch.setattr(webrtc_module, "require_module", lambda *_a, **_kw: web)
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))

        connecting = asyncio.create_task(transport.connect())
        await cleanup_entered.wait()
        for _ in range(cancel_count):
            connecting.cancel()
            await asyncio.sleep(0)
        release_cleanup.set()

        with pytest.raises(asyncio.CancelledError) as exc_info:
            await connecting

        assert exc_info.value.__cause__ is startup_error
        runner.cleanup.assert_awaited_once()
        assert transport._runner is None

    async def test_concurrent_connects_publish_one_signaling_stack(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat.transports.webrtc as webrtc_module

        setup_entered = asyncio.Event()
        release_setup = asyncio.Event()

        async def block_setup() -> None:
            setup_entered.set()
            await release_setup.wait()

        router = SimpleNamespace(
            add_post=Mock(),
            add_get=Mock(),
            add_options=Mock(),
            add_static=Mock(),
        )
        app = SimpleNamespace(router=router)
        runner = SimpleNamespace(
            setup=AsyncMock(side_effect=block_setup),
            cleanup=AsyncMock(),
        )
        site = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
        web = SimpleNamespace(
            Application=Mock(return_value=app),
            AppRunner=Mock(return_value=runner),
            TCPSite=Mock(return_value=site),
        )
        monkeypatch.setattr(webrtc_module, "require_module", lambda *_a, **_kw: web)
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))

        first = asyncio.create_task(transport.connect())
        await setup_entered.wait()
        second = asyncio.create_task(transport.connect())
        await asyncio.sleep(0)
        web.AppRunner.assert_called_once()

        release_setup.set()
        await asyncio.gather(first, second)

        web.AppRunner.assert_called_once()
        web.TCPSite.assert_called_once()
        runner.setup.assert_awaited_once()
        site.start.assert_awaited_once()
        await transport.disconnect()

    async def test_cancelled_disconnect_blocks_reconnect_until_cleanup_retry(
        self,
    ) -> None:
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))
        stop_entered = asyncio.Event()

        async def block_stop() -> None:
            stop_entered.set()
            await asyncio.Event().wait()

        site = SimpleNamespace(
            stop=AsyncMock(side_effect=block_stop),
        )
        runner = SimpleNamespace(cleanup=AsyncMock())
        transport._connected = True
        transport._site = site
        transport._runner = runner

        disconnecting = asyncio.create_task(transport.disconnect())
        await stop_entered.wait()
        disconnecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disconnecting

        assert transport._site is site
        assert transport._runner is runner
        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            await transport.connect()

        site.stop = AsyncMock()
        await transport.disconnect()
        assert transport._site is None
        assert transport._runner is None
        assert transport._disconnect_cleanup_error is None

    async def test_disconnect_preserves_caller_cancellation_while_reaping_consumer(
        self,
    ) -> None:
        transport = WebRTCTransport(WebRTCTransportConfig(static_dir=None))
        child_cancelled = asyncio.Event()
        release_child = asyncio.Event()

        async def cancellation_resistant_consumer() -> None:
            while not release_child.is_set():
                try:
                    await release_child.wait()
                except asyncio.CancelledError:
                    child_cancelled.set()

        transport._connected = True
        transport._consume_task = asyncio.create_task(cancellation_resistant_consumer())

        disconnecting = asyncio.create_task(transport.disconnect())
        await child_cancelled.wait()
        disconnecting.cancel()
        release_child.set()

        with pytest.raises(asyncio.CancelledError):
            await disconnecting

        assert isinstance(transport._disconnect_cleanup_error, RuntimeError)
        assert transport._consume_task is None
        with pytest.raises(RuntimeError, match="cleanup is incomplete"):
            await transport.connect()

        await transport.disconnect()

        assert transport._disconnect_cleanup_error is None

    async def test_inbound_consume_ignores_pyav_plane_padding(self):
        transport = WebRTCTransport()
        target_format = transport._config.audio_format

        class _StereoLayout:
            channels = (object(), object())

        class _PackedFormat:
            is_planar = False
            bytes = 2

        class _PaddedDecodedFrame:
            sample_rate = 48_000
            samples = 960
            layout = _StereoLayout()
            format = _PackedFormat()

            def __init__(self) -> None:
                # 20 ms of valid packed stereo PCM at 48 kHz. The fake plane
                # above mirrors PyAV's padded decoded aiortc buffers; the
                # transport must use only these valid samples.
                valid_pcm = bytes(960 * 2 * 2)
                self.planes = [valid_pcm + (b"\xff" * (23_040 - len(valid_pcm)))]

            def to_ndarray(self):  # pragma: no cover - must not be used
                raise AssertionError("WebRTC inbound extraction must not require NumPy")

        class _OneFrameTrack:
            def __init__(self) -> None:
                self._delivered = False

            async def recv(self) -> object:
                if self._delivered:
                    raise StopAsyncIteration
                self._delivered = True
                return _PaddedDecodedFrame()

        await transport._consume_audio(_OneFrameTrack(), peer=transport._peer_epoch.capture())

        chunks = [chunk async for chunk in transport.receive_audio()]
        assert len(chunks) == 1
        assert chunks[0].format == target_format
        assert len(chunks[0].data) == int(target_format.bytes_per_second * 0.02)
        assert chunks[0].duration_ms == 20


@pytest.mark.integration_socket
@pytest.mark.skipif(not _HAS_WEBRTC_DEPS, reason="aiortc/aiohttp not installed")
class TestWebRTCTransportLifecycle(_UsesPytestTcpPortFactory):
    async def test_connect_disconnect(self):
        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port)
        transport = WebRTCTransport(config)

        await transport.connect()
        assert transport.is_connected

        await transport.disconnect()
        assert not transport.is_connected

    async def test_default_host_serves_health_on_loopback(self):
        import aiohttp

        port = self._unused_port()
        config = WebRTCTransportConfig(port=port, static_dir=None)
        transport = WebRTCTransport(config)

        await transport.connect()
        try:
            async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
                async with session.get(f"http://127.0.0.1:{port}/health") as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data["status"] == "ok"
        finally:
            await transport.disconnect()

    async def test_disconnect_idempotent(self):
        transport = WebRTCTransport()
        await transport.disconnect()
        assert not transport.is_connected

    async def test_connect_idempotent(self):
        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port)
        transport = WebRTCTransport(config)

        await transport.connect()
        await transport.connect()  # Should not raise.
        assert transport.is_connected

        await transport.disconnect()

    async def test_root_redirects_to_bundled_client_when_present(self, tmp_path):
        import aiohttp

        client = tmp_path / "webrtc_client.html"
        client.write_text("<html></html>", encoding="utf-8")

        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port, static_dir=str(tmp_path))
        transport = WebRTCTransport(config)
        await transport.connect()

        async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
            async with session.get(f"http://127.0.0.1:{port}/", allow_redirects=False) as resp:
                assert resp.status == 302
                assert resp.headers["Location"] == "/webrtc_client.html"

        await transport.disconnect()

    async def test_root_returns_endpoint_hint_without_static_client(self):
        import aiohttp

        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port, static_dir=None)
        transport = WebRTCTransport(config)
        await transport.connect()

        async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
            async with session.get(f"http://127.0.0.1:{port}/") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["service"] == "easycat-webrtc-signaling"
                assert "/offer" in data["endpoints"]
                assert "/stats" in data["endpoints"]
                assert "Access-Control-Allow-Origin" not in resp.headers

        await transport.disconnect()

    async def test_failed_connect_does_not_leave_stale_bundled_client_state(
        self,
        tmp_path,
        monkeypatch,
    ):
        import aiohttp

        client = tmp_path / "webrtc_client.html"
        client.write_text("<html></html>", encoding="utf-8")

        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port, static_dir=str(tmp_path))
        transport = WebRTCTransport(config)

        async def broken_start(_self):
            raise RuntimeError("port busy")

        monkeypatch.setattr(aiohttp.web.TCPSite, "start", broken_start)

        with pytest.raises(RuntimeError, match="port busy"):
            await transport.connect()

        monkeypatch.undo()

        assert transport._app is None
        assert transport._runner is None
        assert transport._site is None

        # Retry on same instance without static files should not keep stale
        # redirect behavior from the failed attempt.
        transport._config.static_dir = None
        await transport.connect()

        async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
            async with session.get(f"http://127.0.0.1:{port}/") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["service"] == "easycat-webrtc-signaling"

        await transport.disconnect()

    async def test_config_endpoint_omits_hidden_turn_urls_by_default(self):
        import aiohttp

        port = self._unused_port()
        servers = [
            ICEServer(
                urls=["stun:stun.example.com:3478", "turn:turn.example.com:3478"],
                username="user",
                credential="pass",
            ),
        ]
        config = WebRTCTransportConfig(host="127.0.0.1", port=port, ice_servers=servers)
        transport = WebRTCTransport(config)
        await transport.connect()

        async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
            async with session.get(f"http://127.0.0.1:{port}/config") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert "iceServers" in data
                # Public config remains valid for browsers: hidden TURN URLs
                # disappear, while STUN from a mixed entry remains available.
                assert data["iceServers"] == [{"urls": ["stun:stun.example.com:3478"]}]

        await transport.disconnect()

    async def test_config_endpoint_can_expose_turn_credentials(self):
        import aiohttp

        port = self._unused_port()
        servers = [
            ICEServer(
                urls=["turn:turn.example.com:3478"],
                username="user",
                credential="pass",
            ),
        ]
        config = WebRTCTransportConfig(
            host="127.0.0.1",
            port=port,
            ice_servers=servers,
            expose_ice_credentials=True,
        )
        transport = WebRTCTransport(config)
        await transport.connect()

        async with aiohttp.ClientSession() as session:  # noqa: SIM117 nested scopes clarify setup and cleanup
            async with session.get(f"http://127.0.0.1:{port}/config") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data["iceServers"] == [
                    {
                        "urls": ["turn:turn.example.com:3478"],
                        "username": "user",
                        "credential": "pass",
                    }
                ]

        await transport.disconnect()

    async def test_cors_preflight_allows_same_origin(self):
        import aiohttp

        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port)
        transport = WebRTCTransport(config)
        await transport.connect()

        origin = f"http://127.0.0.1:{port}"
        async with (
            aiohttp.ClientSession() as session,
            session.options(
                f"http://127.0.0.1:{port}/offer",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "POST",
                },
            ) as resp,
        ):
            assert resp.status == 200
            assert resp.headers["Access-Control-Allow-Origin"] == origin
            assert resp.headers["Access-Control-Allow-Methods"] == "POST, GET, OPTIONS"

        await transport.disconnect()

    async def test_receive_audio_ends_on_disconnect(self):
        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port)
        transport = WebRTCTransport(config)
        await transport.connect()

        chunks: list[AudioChunk] = []

        async def collect():
            async for chunk in transport.receive_audio():
                chunks.append(chunk)

        task = asyncio.create_task(collect())
        await asyncio.sleep(0.05)
        await transport.disconnect()
        await asyncio.wait_for(task, timeout=2.0)
        # Should have exited cleanly.

    async def test_send_audio_no_peer(self):
        """send_audio reports False when no peer is connected."""
        port = self._unused_port()
        config = WebRTCTransportConfig(host="127.0.0.1", port=port)
        transport = WebRTCTransport(config)
        await transport.connect()

        chunk = make_chunk()
        delivered = await transport.send_audio(chunk)
        assert delivered is False

        await transport.disconnect()

    async def test_send_audio_reports_drop_after_peer_disconnect(self):
        """After the peer connection drops, send_audio must return False so
        the session stops emitting AudioOut for audio no one will hear."""
        transport = WebRTCTransport()
        # Pretend a peer connected: populate the fields that gate send_audio.
        transport._pc = object()  # type: ignore[assignment]
        transport._outbound_track = object()

        chunk = make_chunk()
        # With a live track, send_audio accepts the chunk.
        delivered_while_live = await transport.send_audio(chunk)
        assert delivered_while_live is True

        # Simulate the connectionstatechange handler's "disconnected" branch.
        transport._outbound_track = None

        delivered_after_drop = await transport.send_audio(chunk)
        assert delivered_after_drop is False


class TestConsumeAudioSentinel:
    """Verify that _consume_audio enqueues a sentinel when the track ends."""

    async def test_track_recv_raises_stops_receive_audio(self):
        """When track.recv() raises, _consume_audio's finally block enqueues
        a sentinel so that receive_audio() terminates instead of blocking."""
        transport = WebRTCTransport(WebRTCTransportConfig())
        transport._init_audio_queue(200)
        transport._connected = True

        # Fake track whose recv() signals end-of-stream immediately.
        class _FakeTrack:
            async def recv(self):
                raise StopAsyncIteration

        # Run _consume_audio — it should enqueue a sentinel via the finally block.
        await transport._consume_audio(_FakeTrack(), peer=transport._peer_epoch.capture())

        # receive_audio() should now terminate promptly.
        chunks: list[AudioChunk] = []
        async for chunk in transport.receive_audio():
            chunks.append(chunk)

        assert chunks == []

    async def test_sentinel_delivered_when_queue_is_full(self):
        """Even when the inbound queue is full, the sentinel must be delivered
        so that receive_audio() does not block forever."""
        transport = WebRTCTransport(WebRTCTransportConfig(max_pending_chunks=2))
        transport._init_audio_queue(2)
        transport._connected = True

        # Fill the queue completely.
        for _ in range(2):
            transport._enqueue_chunk(make_chunk(), context="test")

        # Fake track that ends immediately.
        class _FakeTrack:
            async def recv(self):
                raise StopAsyncIteration

        await transport._consume_audio(_FakeTrack(), peer=transport._peer_epoch.capture())

        # receive_audio() must still terminate (sentinel was force-enqueued).
        chunks: list[AudioChunk] = []
        async for chunk in transport.receive_audio():
            chunks.append(chunk)

        # One chunk was dropped to make room for the sentinel; at most 1 chunk.
        assert len(chunks) <= 2


class TestWebRTCDegradedEvents:
    """SDP negotiation failure and inbound-track crash must surface a
    ``TransportDegraded`` so they land in the journal, not just the log."""

    async def test_negotiation_failure_emits_non_fatal_and_coalesces(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)

        async def _boom(self) -> None:
            raise RuntimeError("sdp boom")

        monkeypatch.setattr(_FakeRTCPeerConnection, "createAnswer", _boom)
        transport = WebRTCTransport()
        transport._prepare_external_signaling(_FakeWeb)
        bus = EventBus()
        received: list[TransportDegraded] = []
        bus.subscribe(TransportDegraded, lambda e: received.append(e))
        transport._event_bus = bus

        # A client looping malformed SDP must not flood the journal with one
        # fatal event per request: the failure is recoverable, so the emit is
        # non-fatal and subject to the 1.0s coalescing window.
        for _ in range(3):
            resp = await transport._handle_offer(_FakeOfferRequest())
            assert resp.status == 400
            for _ in range(5):
                await asyncio.sleep(0)

        assert [e.reason for e in received] == [_DEGRADED_NEGOTIATION_FAILED]
        assert received[0].provider == "webrtc"
        assert received[0].fatal is False
        assert transport._degraded_suppressed.get((_DEGRADED_NEGOTIATION_FAILED, False), 0) == 2

    async def test_inbound_consume_error_emits_degraded(self, monkeypatch):
        _install_fake_webrtc_modules(monkeypatch)
        transport = WebRTCTransport()
        bus = EventBus()
        received: list[TransportDegraded] = []
        bus.subscribe(TransportDegraded, lambda e: received.append(e))
        transport._event_bus = bus

        class _BadTrack:
            async def recv(self):
                raise RuntimeError("decode boom")

        await transport._consume_audio(_BadTrack(), peer=transport._peer_epoch.capture())

        for _ in range(5):
            await asyncio.sleep(0)
        evt = next(e for e in received if e.reason == _DEGRADED_INBOUND_CONSUME_ERROR)
        assert evt.provider == "webrtc"
        assert evt.fatal is False

    async def test_outbound_queue_full_emits_degraded(self):
        """A dropped outbound TTS frame must surface a ``TransportDegraded`` so
        backpressure is visible in the journal, not just a logger.debug line."""
        transport = WebRTCTransport()
        # Pretend a peer connected so send_audio reaches the enqueue path.
        transport._pc = object()  # type: ignore[assignment]
        transport._outbound_track = object()
        bus = EventBus()
        received: list[TransportDegraded] = []
        bus.subscribe(TransportDegraded, lambda e: received.append(e))
        transport._event_bus = bus

        # Force the outbound source to always reject the frame as if full.
        transport._outbound.enqueue = lambda *a, **k: False  # type: ignore[method-assign]

        delivered = await transport.send_audio(make_chunk())
        assert delivered is False

        for _ in range(5):
            await asyncio.sleep(0)
        evt = next(e for e in received if e.reason == _DEGRADED_OUTBOUND_QUEUE_FULL)
        assert evt.provider == "webrtc"
        assert evt.fatal is False
