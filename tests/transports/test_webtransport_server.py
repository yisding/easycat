"""The WebTransport listener: how it starts, takes clients, and stops."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

import easycat.transports._webtransport_h3 as h3_module
import easycat.transports.webtransport as webtransport_module
from easycat._internal.auth import LocalPagesAuth
from easycat._internal.task_scope import RuntimeScope, RuntimeScopeState, RuntimeSupervisor
from easycat.app import VoiceApp
from easycat.server import WebTransportServerConfig
from easycat.transports._webtransport_h3 import (
    _preflight_aioquic_backpressure_api,
)
from easycat.transports.webtransport import (
    WebTransportConnectionTransport,
    WebTransportServer,
    WebTransportTransportConfig,
)

from ._webtransport_helpers import (
    _aioquic_available,
    _build_connection_transport,
    _FakeH3,
    _FakeQuicProtocol,
)


class TestWebTransportServerWiring:
    def test_config_defaults_to_loopback_without_auth(self) -> None:
        config = WebTransportTransportConfig()
        assert config.host == "127.0.0.1"
        assert config.auth_token is None
        assert config.allow_query_token is False
        assert config.unsafe_allow_no_auth is False
        server = WebTransportServer(config, lambda _transport: asyncio.sleep(0))
        assert isinstance(server._auth_policy, LocalPagesAuth)

    def test_server_keeps_auth_token_out_of_per_session_config(self) -> None:
        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        server = WebTransportServer(
            WebTransportTransportConfig(auth_token="sekrit"),
            _noop,
        )

        assert server._auth_policy is not None
        assert server._session_config.auth_token is None

    @pytest.mark.skipif(
        not _aioquic_available(),
        reason="aioquic not installed ([webtransport] extra)",
    )
    async def test_installed_aioquic_passes_backpressure_preflight(self) -> None:
        _preflight_aioquic_backpressure_api()

    async def test_backpressure_preflight_rejects_missing_private_buffer(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class FakeConfiguration:
            def __init__(self, *, is_client: bool) -> None:
                self.is_client = is_client

        class FakeQuic:
            def __init__(self, *, configuration: object) -> None:
                self.configuration = configuration
                self._streams: dict[int, object] = {}

            def get_next_available_stream_id(self) -> int:
                return 0

            def send_stream_data(self, stream_id: int, _data: bytes) -> None:
                self._streams[stream_id] = SimpleNamespace(sender=object())

        class FakeProtocol:
            def __init__(self, quic: FakeQuic) -> None:
                self._quic = quic

        modules = {
            "aioquic.quic.configuration": SimpleNamespace(QuicConfiguration=FakeConfiguration),
            "aioquic.quic.connection": SimpleNamespace(QuicConnection=FakeQuic),
        }
        monkeypatch.setattr(
            h3_module,
            "require_module",
            lambda name, **_kwargs: modules[name],
        )
        monkeypatch.setattr(h3_module, "_get_protocol_class", lambda: FakeProtocol)

        with pytest.raises(
            RuntimeError,
            match=r"QuicStream\.sender\._buffer missing.*Required access path",
        ):
            _preflight_aioquic_backpressure_api()

    async def test_start_preflights_before_binding(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        monkeypatch.setattr(
            webtransport_module,
            "_build_quic_configuration",
            lambda _cert, _key: object(),
        )

        def fail_preflight() -> None:
            raise RuntimeError("incompatible aioquic")

        monkeypatch.setattr(
            webtransport_module,
            "_preflight_aioquic_backpressure_api",
            fail_preflight,
        )

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            _noop,
        )
        with pytest.raises(RuntimeError, match="incompatible aioquic"):
            await server.start()
        assert server._server is None
        assert server._started is False

    async def test_start_requires_cert(self) -> None:
        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        server = WebTransportServer(WebTransportTransportConfig(), _noop)
        with pytest.raises(ValueError, match="certfile and keyfile"):
            await server.start()

    @pytest.mark.parametrize("auth_token", [None, "   "])
    async def test_start_refuses_public_bind_without_auth_before_tls_setup(
        self,
        auth_token: str | None,
    ) -> None:
        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        server = WebTransportServer(
            WebTransportTransportConfig(
                host="0.0.0.0",
                certfile="cert.pem",
                keyfile="key.pem",
                auth_token=auth_token,
            ),
            _noop,
        )
        with pytest.raises(ValueError) as exc:
            await server.start()
        assert "0.0.0.0" in str(exc.value)
        assert "unsafe_allow_no_auth" in str(exc.value)

    @pytest.mark.parametrize(
        "config",
        [
            WebTransportTransportConfig(host="0.0.0.0", auth_token="sekrit"),
            WebTransportTransportConfig(host="0.0.0.0", unsafe_allow_no_auth=True),
        ],
    )
    async def test_public_bind_auth_or_explicit_escape_reaches_tls_validation(
        self,
        config: WebTransportTransportConfig,
    ) -> None:
        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        with pytest.raises(ValueError, match="certfile and keyfile"):
            await WebTransportServer(config, _noop).start()

    async def test_stop_is_idempotent_before_start(self) -> None:
        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"), _noop
        )
        await server.stop()

    @staticmethod
    def _patch_server_start_dependencies(
        monkeypatch: pytest.MonkeyPatch,
        serve: Any,
    ) -> None:
        monkeypatch.setattr(
            webtransport_module,
            "_build_quic_configuration",
            lambda _cert, _key: object(),
        )
        monkeypatch.setattr(
            webtransport_module,
            "_preflight_aioquic_backpressure_api",
            lambda: None,
        )
        monkeypatch.setattr(
            webtransport_module,
            "_protocol_factory",
            lambda **_kwargs: object(),
        )
        monkeypatch.setattr(
            webtransport_module,
            "require_module",
            lambda *_args, **_kwargs: SimpleNamespace(serve=serve),
        )

    async def test_start_authorizes_the_backend_capability(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import easycat._internal.auth as auth_module

        serve = AsyncMock()
        self._patch_server_start_dependencies(monkeypatch, serve)
        error = RuntimeError("rejected at backend capability")
        guard_calls = 0

        def guard(*_args: object, **_kwargs: object) -> None:
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls == 2:
                raise error

        monkeypatch.setattr(auth_module, "enforce_bind_guard", guard)
        monkeypatch.setattr(webtransport_module, "enforce_bind_guard", guard)
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )

        with pytest.raises(RuntimeError, match="rejected at backend capability") as exc_info:
            await server.start()

        assert exc_info.value is error
        assert guard_calls == 2
        serve.assert_not_awaited()
        assert server._server is None
        assert server._started is False

    async def test_start_preserves_exact_backend_exception(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        error = RuntimeError("quic bind failed")
        serve = AsyncMock(side_effect=error)
        self._patch_server_start_dependencies(monkeypatch, serve)
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )

        with pytest.raises(RuntimeError, match="quic bind failed") as exc_info:
            await server.start()

        assert exc_info.value is error
        serve.assert_awaited_once()
        assert server._server is None
        assert server._started is False

    async def test_concurrent_starts_bind_one_server(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        serve_started = asyncio.Event()
        release_serve = asyncio.Event()
        bound = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        serve_calls = 0

        async def serve(*_args: object, **_kwargs: object) -> object:
            nonlocal serve_calls
            serve_calls += 1
            serve_started.set()
            await release_serve.wait()
            return bound

        self._patch_server_start_dependencies(monkeypatch, serve)
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )
        first = asyncio.create_task(server.start())
        await serve_started.wait()
        second = asyncio.create_task(server.start())
        await asyncio.sleep(0)

        assert serve_calls == 1
        assert not second.done()
        release_serve.set()
        await asyncio.gather(first, second)
        assert server._accepting_sessions is True
        await server.stop()

        assert serve_calls == 1
        bound.close.assert_called_once()
        bound.wait_closed.assert_awaited_once()

    async def test_restart_reopens_session_admission(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        first_bound = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        second_bound = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        bounds = iter([first_bound, second_bound])

        async def serve(*_args: object, **_kwargs: object) -> object:
            return next(bounds)

        self._patch_server_start_dependencies(monkeypatch, serve)
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )

        await server.start()
        assert server._can_accept_session() is True
        await server.stop()
        assert server._can_accept_session() is False

        await server.start()
        assert server._can_accept_session() is True
        await server.stop()

        first_bound.close.assert_called_once()
        first_bound.wait_closed.assert_awaited_once()
        second_bound.close.assert_called_once()
        second_bound.wait_closed.assert_awaited_once()

    async def test_stop_during_start_waits_then_closes_published_server(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        serve_started = asyncio.Event()
        release_serve = asyncio.Event()
        bound = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())

        async def serve(*_args: object, **_kwargs: object) -> object:
            serve_started.set()
            await release_serve.wait()
            return bound

        self._patch_server_start_dependencies(monkeypatch, serve)
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )
        starting = asyncio.create_task(server.start())
        await serve_started.wait()
        stopping = asyncio.create_task(server.stop())
        await asyncio.sleep(0)
        assert not stopping.done()

        release_serve.set()
        await asyncio.gather(starting, stopping)

        assert server._started is False
        assert server._accepting_sessions is False
        assert server._server is None
        bound.close.assert_called_once()
        bound.wait_closed.assert_awaited_once()

    async def test_stop_rejects_late_session_during_wait_closed(self) -> None:
        wait_closed_entered = asyncio.Event()
        release_wait_closed = asyncio.Event()
        handler_called = asyncio.Event()

        async def wait_closed() -> None:
            wait_closed_entered.set()
            await release_wait_closed.wait()

        async def handler(_transport: WebTransportConnectionTransport) -> None:
            handler_called.set()

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            handler,
        )
        bound = SimpleNamespace(close=Mock(), wait_closed=AsyncMock(side_effect=wait_closed))
        server._server = bound
        server._started = True
        server._accepting_sessions = True

        stopping = asyncio.create_task(server.stop())
        await wait_closed_entered.wait()

        late_protocol = _FakeQuicProtocol()
        late_transport = WebTransportConnectionTransport(
            h3=_FakeH3(),  # type: ignore[arg-type]
            quic_protocol=late_protocol,  # type: ignore[arg-type]
            session_id=0,
        )
        assert server._can_accept_session() is False
        server._dispatch_session(late_transport)

        assert late_protocol.close_calls == [(0, "server not accepting sessions")]
        assert server._handler_tasks == set()
        assert handler_called.is_set() is False

        release_wait_closed.set()
        await stopping

        assert server._started is False
        assert server._accepting_sessions is False
        assert server._server is None
        assert server._handler_tasks == set()

    async def test_server_cleanup_failures_are_best_effort_and_retryable(self) -> None:
        async def _noop(_transport: WebTransportConnectionTransport) -> None:
            return

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            _noop,
        )
        bound = SimpleNamespace(
            close=Mock(side_effect=[RuntimeError("server close failed"), None]),
            wait_closed=AsyncMock(side_effect=[RuntimeError("server wait failed"), None]),
        )
        server._server = bound
        server._started = True

        with pytest.raises(RuntimeError, match="server close failed"):
            await server.stop()

        bound.close.assert_called_once()
        bound.wait_closed.assert_awaited_once()
        assert server._started is False
        assert server._server is bound
        with pytest.raises(RuntimeError, match="previous cleanup is incomplete"):
            await server.start()

        await server.stop()

        assert bound.close.call_count == 2
        assert bound.wait_closed.await_count == 2
        assert server._server is None
        assert server._cleanup_error is None

    async def test_server_stop_does_not_hide_attribute_error_from_wait_closed(self) -> None:
        async def _noop(_transport: WebTransportConnectionTransport) -> None:
            return

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            _noop,
        )
        wait_error = AttributeError("wait implementation failed")
        bound = SimpleNamespace(
            close=Mock(),
            wait_closed=AsyncMock(side_effect=wait_error),
        )
        server._server = bound
        server._started = True

        with pytest.raises(AttributeError, match="wait implementation failed"):
            await server.stop()

        assert server._cleanup_error is wait_error
        assert server._server is bound

    async def test_handler_disconnect_failure_is_retained_and_retried_by_stop(self) -> None:
        async def _noop(_transport: WebTransportConnectionTransport) -> None:
            return

        server = WebTransportServer(
            WebTransportTransportConfig(max_concurrent_sessions=1),
            _noop,
        )
        server._started = True
        server._accepting_sessions = True
        transport = _build_connection_transport()
        stop_error = RuntimeError("session stop failed once")
        session = SimpleNamespace(
            start=AsyncMock(),
            stop=AsyncMock(side_effect=[stop_error, None]),
            close_connection=Mock(),
        )
        transport._session = session  # type: ignore[assignment]

        await server._run_handler(transport)

        assert transport._session_stop_pending is True
        assert server._pending_transport_cleanup == {transport}
        assert server._cleanup_error is stop_error
        assert server._can_accept_session() is False

        await server.stop()

        assert session.stop.await_count == 2
        assert transport._session_stop_pending is False
        assert server._pending_transport_cleanup == set()
        assert server._cleanup_error is None

    async def test_handler_does_not_suppress_process_control_from_disconnect(self) -> None:
        async def _noop(_transport: WebTransportConnectionTransport) -> None:
            return

        server = WebTransportServer(WebTransportTransportConfig(), _noop)
        stop = SystemExit("stop process")
        transport = SimpleNamespace(
            connect=AsyncMock(),
            disconnect=AsyncMock(side_effect=stop),
            _disconnect_cleanup_error=None,
        )

        with pytest.raises(SystemExit, match="stop process"):
            await server._run_handler(transport)  # type: ignore[arg-type]

        assert server._pending_transport_cleanup == set()
        assert server._cleanup_error is None

    async def test_stop_retains_transport_cleanup_until_a_later_retry_succeeds(self) -> None:
        async def _noop(_transport: WebTransportConnectionTransport) -> None:
            return

        server = WebTransportServer(WebTransportTransportConfig(), _noop)
        transport = _build_connection_transport()
        first_error = RuntimeError("handler disconnect failed")
        retry_error = RuntimeError("server stop retry failed")
        session = SimpleNamespace(
            start=AsyncMock(),
            stop=AsyncMock(side_effect=[first_error, retry_error, None]),
            close_connection=Mock(),
        )
        transport._session = session  # type: ignore[assignment]

        await server._run_handler(transport)

        with pytest.raises(RuntimeError, match="server stop retry failed"):
            await server.stop()

        assert server._pending_transport_cleanup == {transport}
        assert server._cleanup_error is retry_error

        await server.stop()

        assert session.stop.await_count == 3
        assert server._pending_transport_cleanup == set()
        assert server._cleanup_error is None

    async def test_cancelled_stop_blocks_restart_until_server_cleanup_retry(self) -> None:
        wait_entered = asyncio.Event()

        async def block_wait_closed() -> None:
            wait_entered.set()
            await asyncio.Event().wait()

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )
        bound = SimpleNamespace(
            close=Mock(),
            wait_closed=AsyncMock(side_effect=block_wait_closed),
        )
        server._server = bound
        server._started = True

        stopping = asyncio.create_task(server.stop())
        await wait_entered.wait()
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping

        assert server._started is False
        assert server._server is bound
        assert isinstance(server._cleanup_error, RuntimeError)
        with pytest.raises(RuntimeError, match="previous cleanup is incomplete"):
            await server.start()

        bound.wait_closed = AsyncMock()
        await server.stop()
        assert server._server is None
        assert server._cleanup_error is None

    async def test_stop_bounds_cancellation_resistant_handler_until_retry(self) -> None:
        handler_started = asyncio.Event()
        release_handler = asyncio.Event()

        async def ignores_cancellation() -> None:
            handler_started.set()
            while not release_handler.is_set():
                try:
                    await release_handler.wait()
                except asyncio.CancelledError:
                    continue

        server = WebTransportServer(
            WebTransportTransportConfig(
                certfile="cert.pem",
                keyfile="key.pem",
                force_shutdown_timeout_s=0.01,
            ),
            lambda _transport: asyncio.sleep(0),
        )
        bound = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
        server._server = bound
        server._started = True
        handler = asyncio.create_task(ignores_cancellation())
        server._handler_task_scope.adopt_task(handler)
        await handler_started.wait()

        with pytest.raises(RuntimeError, match="session handler.*did not stop"):
            await asyncio.wait_for(server.stop(), timeout=1)

        assert handler in server._handler_tasks
        assert server._server is None
        assert server._cleanup_error is not None
        with pytest.raises(RuntimeError, match="previous cleanup is incomplete"):
            await server.start()

        release_handler.set()
        await handler
        await server.stop()

        assert server._handler_tasks == set()
        assert server._cleanup_error is None

    async def test_stop_bounds_cancellation_resistant_listener_until_retry(self) -> None:
        wait_entered = asyncio.Event()
        release_wait_closed = asyncio.Event()

        async def ignores_cancellation() -> None:
            wait_entered.set()
            while not release_wait_closed.is_set():
                try:
                    await release_wait_closed.wait()
                except asyncio.CancelledError:
                    continue

        server = WebTransportServer(
            WebTransportTransportConfig(
                certfile="cert.pem",
                keyfile="key.pem",
                force_shutdown_timeout_s=0.01,
            ),
            lambda _transport: asyncio.sleep(0),
        )
        bound = SimpleNamespace(
            close=Mock(),
            wait_closed=AsyncMock(side_effect=ignores_cancellation),
        )
        server._server = bound
        server._started = True

        stopping = asyncio.create_task(server.stop())
        await wait_entered.wait()
        standalone = server._listener_task_scope.scope
        assert standalone is not None
        assert standalone.tasks("webtransport_listener_close") == (
            server._server_wait_closed_task,
        )
        with pytest.raises(RuntimeError, match="listener did not close"):
            await asyncio.wait_for(stopping, timeout=1)

        assert server._server is bound
        assert server._cleanup_error is not None
        with pytest.raises(RuntimeError, match="previous cleanup is incomplete"):
            await server.start()

        # A retry while the first cancellation-resistant waiter is still live
        # must re-await it, not invoke ``wait_closed()`` a second time against
        # the same aioquic server.
        with pytest.raises(RuntimeError, match="listener did not close"):
            await asyncio.wait_for(server.stop(), timeout=1)
        assert bound.wait_closed.await_count == 1

        release_wait_closed.set()
        await asyncio.sleep(0)
        await server.stop()

        assert server._server is None
        assert server._cleanup_error is None
        assert bound.wait_closed.await_count == 1
        assert standalone.state is RuntimeScopeState.CLOSED

    async def test_listener_close_uses_attached_server_scope(self) -> None:
        wait_entered = asyncio.Event()
        release_wait_closed = asyncio.Event()

        async def wait_closed() -> None:
            wait_entered.set()
            await release_wait_closed.wait()

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )
        root = RuntimeScope.create_root(
            name="application",
            root_id="test-root:webtransport-listener",
            supervisor=RuntimeSupervisor(capacity=1),
            survivor_capacity=1,
        )
        server.set_runtime_scope(root, name="webtransport-server-runtime")
        server._server = SimpleNamespace(close=Mock(), wait_closed=wait_closed)
        server._started = True

        stopping = asyncio.create_task(server.stop())
        await wait_entered.wait()

        assert root.tasks("webtransport_listener_close") == (server._server_wait_closed_task,)
        assert "transport-listener" in root.cohorts(force=False)

        release_wait_closed.set()
        await stopping

        assert not root.tasks("webtransport_listener_close")

    async def test_attached_listener_timeout_detaches_waiter_from_root(self) -> None:
        wait_entered = asyncio.Event()
        release_wait_closed = asyncio.Event()

        async def ignores_cancellation() -> None:
            wait_entered.set()
            while not release_wait_closed.is_set():
                try:
                    await release_wait_closed.wait()
                except asyncio.CancelledError:
                    pass

        server = WebTransportServer(
            WebTransportTransportConfig(
                certfile="cert.pem",
                keyfile="key.pem",
                force_shutdown_timeout_s=0.01,
            ),
            lambda _transport: asyncio.sleep(0),
        )
        root = RuntimeScope.create_root(
            name="application",
            root_id="test-root:stubborn-webtransport-listener",
            supervisor=RuntimeSupervisor(capacity=1),
            survivor_capacity=1,
        )
        server.set_runtime_scope(root, name="webtransport-server-runtime")
        server._server = SimpleNamespace(close=Mock(), wait_closed=ignores_cancellation)
        server._started = True

        stopping = asyncio.create_task(server.stop())
        await wait_entered.wait()
        signal = root.signal_cohort("transport-listener", force=True)
        with pytest.raises(RuntimeError, match="listener did not close"):
            await stopping

        await asyncio.wait_for(root.drain_cohort(signal), timeout=0.1)
        assert root.empty
        assert server._detached_listener_task_scope.tasks() == (server._server_wait_closed_task,)

        release_wait_closed.set()
        await server.stop()
        await root.close()

    async def test_stop_safe_when_called_from_within_handler(self) -> None:
        """A handler that triggers ``server.stop()`` mustn't deadlock by
        gathering its own task."""
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda transport: asyncio.sleep(0),  # type: ignore[arg-type]
        )
        server._started = True

        # Run ``stop()`` from within a separate task so that
        # ``asyncio.current_task()`` inside ``stop()`` reliably matches
        # the handler-task registration on every Python version.
        # (3.11's ``asyncio.wait_for`` wraps the inner coro in a new
        # task, which would otherwise hide a deadlock.)
        async def handler_calls_stop() -> None:
            handler_task = asyncio.current_task()
            assert handler_task is not None
            server._handler_task_scope.adopt_task(handler_task)
            await server.stop()

        await asyncio.wait_for(asyncio.create_task(handler_calls_stop()), timeout=1)
        await server.stop()

    async def test_max_concurrent_sessions_force_closes_overflow(self) -> None:
        """``disconnect()`` does nothing before ``connect()``, so it cannot turn one away."""
        cfg = WebTransportTransportConfig(
            certfile="cert.pem",
            keyfile="key.pem",
            max_concurrent_sessions=2,
        )
        handler_started = asyncio.Event()
        release_handlers = asyncio.Event()
        handler_start_count = 0

        async def _handler(_t: WebTransportConnectionTransport) -> None:
            nonlocal handler_start_count
            handler_start_count += 1
            if handler_start_count == 2:
                handler_started.set()
            await release_handlers.wait()

        server = WebTransportServer(cfg, _handler)
        server._started = True
        server._accepting_sessions = True

        def _make_transport() -> tuple[WebTransportConnectionTransport, _FakeQuicProtocol]:
            proto = _FakeQuicProtocol()
            t = WebTransportConnectionTransport(
                h3=_FakeH3(),  # type: ignore[arg-type]
                quic_protocol=proto,  # type: ignore[arg-type]
                session_id=0,
            )
            return t, proto

        accepted = [_make_transport() for _ in range(2)]
        for t, _proto in accepted:
            server._dispatch_session(t)
        await asyncio.wait_for(handler_started.wait(), timeout=1.0)
        assert len(server._handler_tasks) == 2

        # Third session is over the cap → force-closed, handler not invoked.
        overflow, overflow_proto = _make_transport()
        server._dispatch_session(overflow)
        assert overflow_proto.close_calls == [(0, "server not accepting sessions")]
        assert len(server._handler_tasks) == 2

        release_handlers.set()
        await asyncio.gather(*server._handler_tasks, return_exceptions=True)

    async def test_dispatch_handler_uses_attached_server_scope(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(_transport: WebTransportConnectionTransport) -> None:
            started.set()
            await release.wait()

        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            handler,
        )
        root = RuntimeScope.create_root(
            name="application",
            root_id="test-root:webtransport-handlers",
            supervisor=RuntimeSupervisor(capacity=1),
            survivor_capacity=1,
        )
        server.set_runtime_scope(root, name="webtransport-server-runtime")
        server._started = True
        server._accepting_sessions = True
        transport = WebTransportConnectionTransport(
            h3=_FakeH3(),  # type: ignore[arg-type]
            quic_protocol=_FakeQuicProtocol(),  # type: ignore[arg-type]
            session_id=0,
        )

        server._dispatch_session(transport)
        await started.wait()
        task = root.tasks("webtransport_handler")[0]

        assert server._handler_tasks == {task}
        assert "transport-handlers" in root.cohorts(force=False)

        release.set()
        await task
        await asyncio.sleep(0)

        assert not root.tasks("webtransport_handler")
        await server.stop()

    async def test_completed_standalone_handler_closes_local_runtime_root(self) -> None:
        release = asyncio.Event()
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: release.wait(),
        )
        server._started = True
        server._accepting_sessions = True
        transport = WebTransportConnectionTransport(
            h3=_FakeH3(),  # type: ignore[arg-type]
            quic_protocol=_FakeQuicProtocol(),  # type: ignore[arg-type]
            session_id=0,
        )

        server._dispatch_session(transport)
        await asyncio.sleep(0)
        standalone = server._handler_task_scope.scope
        assert standalone is not None
        task = server._handler_tasks.pop()

        release.set()
        await task
        await server.stop()
        assert standalone.state is RuntimeScopeState.CLOSED

    async def test_standalone_handler_remains_visible_through_transport_cleanup(self) -> None:
        disconnect_started = asyncio.Event()
        release_disconnect = asyncio.Event()
        server = WebTransportServer(
            WebTransportTransportConfig(certfile="cert.pem", keyfile="key.pem"),
            lambda _transport: asyncio.sleep(0),
        )
        server._started = True
        server._accepting_sessions = True
        transport = WebTransportConnectionTransport(
            h3=_FakeH3(),  # type: ignore[arg-type]
            quic_protocol=_FakeQuicProtocol(),  # type: ignore[arg-type]
            session_id=0,
        )
        transport.connect = AsyncMock()

        async def disconnect() -> None:
            disconnect_started.set()
            await release_disconnect.wait()

        transport.disconnect = disconnect  # type: ignore[method-assign]
        server._dispatch_session(transport)
        await disconnect_started.wait()

        task = next(iter(server._handler_tasks))
        assert not task.done()

        release_disconnect.set()
        await task
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not server._handler_tasks
        await server.stop()

    async def test_can_accept_session_gate_reflects_cap(self) -> None:
        """``_can_accept_session`` is the pre-200 gate: the protocol consults
        it before sending the 200 so an over-cap CONNECT gets a clean 503
        instead of 200-then-CONNECTION_CLOSE.
        """
        cfg = WebTransportTransportConfig(
            certfile="cert.pem", keyfile="key.pem", max_concurrent_sessions=2
        )

        async def _noop(transport: WebTransportConnectionTransport) -> None:
            await transport.wait_closed()

        server = WebTransportServer(cfg, _noop)
        assert server._can_accept_session() is False
        server._started = True
        server._accepting_sessions = True
        assert server._can_accept_session() is True

        release_slots = asyncio.Event()

        async def hold_slot() -> None:
            await release_slots.wait()

        held = [asyncio.create_task(hold_slot()) for _ in range(2)]
        for task in held:
            server._handler_task_scope.adopt_task(task)
        try:
            # At the cap → the protocol would send 503 and create no transport.
            assert server._can_accept_session() is False
        finally:
            release_slots.set()
            await asyncio.gather(*held, return_exceptions=True)
            for task in held:
                server._handler_task_scope.discard_task(task)
            await server._handler_task_scope.release_standalone_if_empty()
        assert server._can_accept_session() is True


class _FakeManagedSession:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()

    async def start(self) -> None:
        self.started.set()

    async def stop(self) -> None:
        self.stopped.set()


class _FakeAcceptedWebTransport:
    def __init__(self) -> None:
        self.closed = asyncio.Event()

    async def wait_closed(self) -> None:
        await self.closed.wait()


async def test_the_webtransport_server_manages_session_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import easycat.server.webtransport as webtransport_module

    config = WebTransportServerConfig(certfile="cert.pem", keyfile="key.pem", port=4444)
    stop_event = asyncio.Event()
    accepted_transport = _FakeAcceptedWebTransport()
    server_started = asyncio.Event()
    sessions: list[_FakeManagedSession] = []
    transports: list[object] = []

    class FakeWebTransportServer:
        def __init__(self, cfg: WebTransportTransportConfig, handler: Any) -> None:
            self.config = cfg
            self.handler = handler
            self.task: asyncio.Task[None] | None = None

        async def start(self) -> None:
            assert (self.config.certfile, self.config.port) == ("cert.pem", 4444)
            self.task = asyncio.create_task(self.handler(accepted_transport))
            server_started.set()

        async def stop(self) -> None:
            accepted_transport.closed.set()
            if self.task is not None:
                await asyncio.wait_for(self.task, timeout=1)

    def per_session(_app: VoiceApp, transport: object) -> _FakeManagedSession:
        transports.append(transport)
        session = _FakeManagedSession()
        sessions.append(session)
        return session

    monkeypatch.setattr(webtransport_module, "WebTransportServer", FakeWebTransportServer)

    task = asyncio.create_task(
        webtransport_module.serve(
            VoiceApp(agent=None), config, per_session=per_session, stop=stop_event
        )
    )
    try:
        await asyncio.wait_for(server_started.wait(), timeout=1)
        assert transports == [accepted_transport]
        await asyncio.wait_for(sessions[0].started.wait(), timeout=1)
        stop_event.set()
        await asyncio.wait_for(task, timeout=1)
        await asyncio.wait_for(sessions[0].stopped.wait(), timeout=1)
    finally:
        if not task.done():
            stop_event.set()
            accepted_transport.closed.set()
            await asyncio.wait_for(task, timeout=1)


async def test_webtransport_shutdown_surfaces_failed_session_report(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from easycat.server.session_manager import SessionStopFailure, SessionStopReport
    from easycat.server.webtransport import _shutdown_webtransport_sessions

    report = SessionStopReport(
        attempted_keys=(7,),
        stopped_keys=(),
        failures=(
            SessionStopFailure(key=7, exception=RuntimeError("webtransport teardown failed")),
        ),
    )
    server = SimpleNamespace(stop=AsyncMock())
    manager = SimpleNamespace(stop_all=AsyncMock(return_value=report))

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(
            RuntimeError,
            match="WebTransport shutdown retained 1 session",
        ),
    ):
        await _shutdown_webtransport_sessions(server, manager)  # type: ignore[arg-type]

    assert "WebTransport session shutdown failed to stop 1 of 1 session" in caplog.text
    assert "webtransport teardown failed" in caplog.text
    server.stop.assert_awaited_once()
    manager.stop_all.assert_awaited_once()
