"""The browser server starts to listen, and shuts down, whatever goes wrong."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from easycat.app import VoiceApp
from easycat.server import BrowserServerConfig
from easycat.server import browser as browser_module
from tests.transports._webrtc_fakes import _fake_aiohttp_web, _install_fake_webrtc_modules


async def _serve(
    open_session: Callable[[Any], Any], *, stop: asyncio.Event | None = None, **settings: Any
) -> None:
    """Serve browsers that all get the session which ``open_session(transport)`` returns."""
    await browser_module.serve(
        VoiceApp(agent=None),
        BrowserServerConfig(**settings),
        per_session=lambda _app, transport: open_session(transport),
        stop=stop or asyncio.Event(),
    )


def _no_session(_transport: object) -> None:
    raise AssertionError("no browser connects in this test")


async def test_the_browser_server_cleans_runner_on_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError("port busy")
    web, runner, site = _fake_aiohttp_web(start_error=error)
    monkeypatch.setattr(browser_module, "require_module", lambda *_args, **_kwargs: web)

    with pytest.raises(RuntimeError, match="port busy") as exc_info:
        await _serve(_no_session, static_dir=None)

    assert exc_info.value is error
    runner.setup.assert_awaited_once()
    site.start.assert_awaited_once()
    site.stop.assert_not_awaited()
    runner.cleanup.assert_awaited_once()


async def test_the_browser_server_authorizes_the_backend_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import easycat._internal.auth as auth_module

    web, runner, _site = _fake_aiohttp_web()
    monkeypatch.setattr(browser_module, "require_module", lambda *_args, **_kwargs: web)
    error = RuntimeError("rejected at backend capability")
    guard = Mock(side_effect=error)
    # Only the capability that opens the socket sees this guard.
    monkeypatch.setattr(auth_module, "enforce_bind_guard", guard)

    with pytest.raises(RuntimeError, match="rejected at backend capability") as exc_info:
        await _serve(_no_session, static_dir=None)

    assert exc_info.value is error
    guard.assert_called_once()
    runner.setup.assert_awaited_once()
    web.TCPSite.assert_not_called()
    runner.cleanup.assert_awaited_once()


async def test_the_browser_server_bounds_shutdown(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import easycat.server.capacity as capacity_module
    import easycat.server.session_manager as manager_module

    web, runner, site = _fake_aiohttp_web()
    monkeypatch.setattr(browser_module, "require_module", lambda *_args, **_kwargs: web)
    drain_calls: list[tuple[float, bool, float | None]] = []

    async def record_drain(
        self: object,
        sessions_for_keys: Callable[[], Iterable[tuple[object, object]]],
        *,
        drain_timeout_s: float,
        force_after: bool,
        force_timeout_s: float | None,
        stop_for_key: Callable[[object, bool], object] | None = None,
    ) -> None:
        assert tuple(sessions_for_keys()) == ()
        assert stop_for_key is not None
        drain_calls.append((drain_timeout_s, force_after, force_timeout_s))

    async def hanging_stop_all(_self: object, *, force: bool = False) -> None:
        assert force
        await asyncio.Event().wait()

    monkeypatch.setattr(capacity_module.CapacityGate, "drain", record_drain)
    monkeypatch.setattr(manager_module.SessionManager, "stop_all", hanging_stop_all)
    stop_event = asyncio.Event()
    stop_event.set()

    with caplog.at_level(logging.WARNING):
        await _serve(
            _no_session,
            stop=stop_event,
            static_dir=None,
            drain_timeout_s=0.25,
            force_shutdown_timeout_s=0.01,
        )

    assert drain_calls == [(0.25, True, 0.01)]
    runner.setup.assert_awaited_once()
    site.start.assert_awaited_once()
    site.stop.assert_awaited_once()
    runner.cleanup.assert_awaited_once()
    assert "abandoning final sweep" in caplog.text


async def test_the_browser_server_drains_after_listener_stop_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import easycat.server.capacity as capacity_module

    web, runner, site = _fake_aiohttp_web()
    site.stop = AsyncMock(side_effect=RuntimeError("listener stop failed"))
    monkeypatch.setattr(browser_module, "require_module", lambda *_args, **_kwargs: web)
    drain_called = False

    async def record_drain(
        self: object,
        sessions_for_keys: Callable[[], Iterable[tuple[object, object]]],
        **_kwargs: object,
    ) -> None:
        nonlocal drain_called
        assert tuple(sessions_for_keys()) == ()
        drain_called = True

    monkeypatch.setattr(capacity_module.CapacityGate, "drain", record_drain)
    stop_event = asyncio.Event()
    stop_event.set()

    with pytest.raises(RuntimeError, match="listener stop failed"):
        await _serve(_no_session, stop=stop_event, static_dir=None)

    assert drain_called is True
    runner.cleanup.assert_awaited_once()


async def test_standalone_sweep_scope_survives_timeout_until_task_settles() -> None:
    import gc

    class _Gate:
        def start_draining(self) -> None:
            pass

        async def drain(self, *_args: object, **_kwargs: object) -> None:
            pass

    cancellation_seen = asyncio.Event()
    release = asyncio.Event()

    async def stop_all(*, force: bool) -> None:
        assert force is True
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellation_seen.set()

    manager = SimpleNamespace(stop_all=stop_all)
    before = set(browser_module._STANDALONE_SWEEP_SCOPES)

    await browser_module._shutdown_standalone_webrtc(
        site=SimpleNamespace(stop=AsyncMock()),
        runner=SimpleNamespace(cleanup=AsyncMock()),
        gate=_Gate(),  # type: ignore[arg-type]
        active_sessions={},
        routes=SimpleNamespace(
            _stop_managed_session=AsyncMock(),
            cancel_cleanup_tasks=AsyncMock(),
        ),
        manager=manager,  # type: ignore[arg-type]
        drain_timeout_s=0.0,
        force_shutdown_timeout_s=0.01,
    )
    await cancellation_seen.wait()

    retained = browser_module._STANDALONE_SWEEP_SCOPES - before
    assert len(retained) == 1
    scope = retained.pop()
    tasks = scope.tasks()
    assert len(tasks) == 1
    sweep_task = tasks[0]
    gc.collect()
    assert not sweep_task.done()

    release.set()
    await sweep_task
    await asyncio.sleep(0)

    assert scope not in browser_module._STANDALONE_SWEEP_SCOPES


async def test_standalone_shutdown_surfaces_failed_session_report_and_retains_ledger(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from easycat.server.session_manager import SessionStopFailure, SessionStopReport

    class _Gate:
        def start_draining(self) -> None:
            pass

        async def drain(self, *_args: object, **_kwargs: object) -> None:
            pass

    failure = RuntimeError("webrtc session teardown failed")
    report = SessionStopReport(
        attempted_keys=(41,),
        stopped_keys=(),
        failures=(SessionStopFailure(key=41, exception=failure),),
    )
    sweep_task_names: list[str] = []

    async def stop_all(*, force: bool) -> SessionStopReport[int]:
        assert force is True
        current = asyncio.current_task()
        assert current is not None
        sweep_task_names.append(current.get_name())
        return report

    manager = SimpleNamespace(stop_all=AsyncMock(side_effect=stop_all))
    retained_session = object()
    active_sessions = {41: retained_session}

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(
            RuntimeError,
            match="Standalone WebRTC shutdown retained 1 session",
        ),
    ):
        await browser_module._shutdown_standalone_webrtc(
            site=SimpleNamespace(stop=AsyncMock()),
            runner=SimpleNamespace(cleanup=AsyncMock()),
            gate=_Gate(),  # type: ignore[arg-type]
            active_sessions=active_sessions,
            routes=SimpleNamespace(
                _stop_managed_session=AsyncMock(),
                cancel_cleanup_tasks=AsyncMock(),
            ),
            manager=manager,
            drain_timeout_s=0.0,
            force_shutdown_timeout_s=0.1,
        )

    assert "Standalone WebRTC session shutdown failed to stop 1 of 1 session" in caplog.text
    assert "webrtc session teardown failed" in caplog.text
    assert active_sessions == {41: retained_session}
    manager.stop_all.assert_awaited_once_with(force=True)
    assert sweep_task_names == ["easycat-standalone-webrtc-session-sweep"]


async def test_standalone_shutdown_preserves_drain_cancellation_after_listener_error() -> None:

    class _Gate:
        def start_draining(self) -> None:
            pass

        async def drain(self, *_args: object, **_kwargs: object) -> None:
            raise asyncio.CancelledError

    site = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError("listener failed")))
    runner = SimpleNamespace(cleanup=AsyncMock())
    routes = SimpleNamespace(
        _stop_managed_session=AsyncMock(),
        cancel_cleanup_tasks=AsyncMock(),
    )
    manager = SimpleNamespace(stop_all=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await browser_module._shutdown_standalone_webrtc(
            site=site,
            runner=runner,
            gate=_Gate(),  # type: ignore[arg-type]
            active_sessions={},
            routes=routes,
            manager=manager,
            drain_timeout_s=0.0,
            force_shutdown_timeout_s=0.1,
        )

    routes.cancel_cleanup_tasks.assert_awaited_once()
    manager.stop_all.assert_awaited_once_with(force=True)


async def test_a_public_address_needs_a_token() -> None:
    with pytest.raises(ValueError) as exc:
        await _serve(_no_session, host="0.0.0.0", serve_token=None)

    assert "0.0.0.0" in str(exc.value)
    assert "unsafe_allow_no_auth" in str(exc.value)


@pytest.mark.integration_socket
async def test_a_public_address_without_a_token_needs_the_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_webrtc_modules(monkeypatch)
    stop = asyncio.Event()
    stop.set()

    await _serve(
        _no_session,
        stop=stop,
        host="0.0.0.0",
        port=0,
        static_dir=None,
        serve_token=None,
        unsafe_allow_no_auth=True,
    )
