"""aiohttp-backed debugger server.

Adapts a :class:`DebuggerSource` (a bundle on disk, an in-memory
:class:`RunBundle`, or a live :class:`Session`) into a JSON HTTP API,
WebSocket push channel, and single-page HTML UI rendering the
timeline, per-stage waterfall, pipeline graph, transcript, audio
playback, replay surface, and bundle export.

Routes:

- ``GET  /``                          — static HTML page
- ``GET  /api/manifest``              — bundle/session metadata
- ``GET  /api/records``               — journal records (filterable; ``?q=`` text, ``&regex=1``)
- ``GET  /api/turns``                 — per-turn rollup with stage counts
- ``GET  /api/timeline``              — per-stage span timing per turn
- ``GET  /api/transcript``            — extracted user/agent text per turn
- ``GET  /api/issues``                — severity-ranked issue rollup
- ``GET  /api/artifact/<ref>``        — raw artifact bytes (audio chunks)
- ``GET  /api/audio/concat/<turn>``   — concatenated WAV for one turn (``?track=tts|mic``)
- ``GET  /api/audio/waveform/<turn>`` — greyscale waveform PNG (``?track=tts|mic&w=&h=``)
- ``GET  /api/aec/<turn>``            — AEC diagnostics (ERLE / double-talk / self-echo / tracks)
- ``POST /api/aec/<turn>/vad-whatif`` — re-run VAD at an alternate threshold (bundle only)
- ``POST /api/replay``                — read the bundle's records back in order
- ``POST /api/export``                — export the source as a bundle ZIP (``?turn=`` slices one)
- ``POST /api/annotate``              — persist a per-turn verdict sidecar (bundle only)
- ``GET  /api/annotations``           — read the per-turn verdict sidecar map (bundle only)
- ``GET  /ws``                        — WebSocket push for live updates
"""

from __future__ import annotations

import logging
import socket
import threading
import webbrowser
from pathlib import Path
from typing import Any

from easycat.debug.bundle import RunBundle
from easycat.debugger._aec_routes import AecRoutes
from easycat.debugger._audio_routes import AudioRoutes
from easycat.debugger._bundle_routes import BundleRoutes
from easycat.debugger._core_routes import CoreRoutes
from easycat.debugger._dev_routes import DevRoutes, _DevDebuggerState, _empty_dev_source
from easycat.debugger._install_hint import DEBUGGER_INSTALL_HINT
from easycat.debugger._live_feed import LiveFeed
from easycat.debugger._origin_guard import make_origin_guard
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import (
    DebuggerSource,
    _bundle_source,
    _exportable_session_source,
    _run_bundle_source,
)

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _ensure_aiohttp() -> None:
    """Explain how to install the debugger extra when aiohttp is absent."""
    try:
        import aiohttp  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(DEBUGGER_INSTALL_HINT) from exc


def _make_app(
    source: DebuggerSource,
    *,
    allow_remote: bool = False,
    registry: Any | None = None,
) -> Any:
    """Build the aiohttp application from the debugger's route groups."""
    _ensure_aiohttp()
    from aiohttp import WSMsgType, web

    dev = _DevDebuggerState(registry) if registry is not None else None
    # Every handler reads through the proxy, so selecting a new dev session
    # re-points the whole route surface without rebuilding it.
    if dev is not None:
        source = dev.proxy_source()

    live_feed = LiveFeed(source, web=web, ws_msg_type=WSMsgType, dev=dev)
    groups: list[RouteGroup] = [
        CoreRoutes(source, web=web),
        AudioRoutes(source, web=web),
        AecRoutes(source, web=web),
        BundleRoutes(source, web=web),
        live_feed,
    ]
    # Dev-only routes do not exist unless a registry is attached.
    if dev is not None:
        groups.append(DevRoutes(source, web=web, dev=dev))

    app = web.Application(middlewares=[make_origin_guard(web, allow_remote=allow_remote)])
    for group in groups:
        app.add_routes(group.route_table())
    app.on_shutdown.append(live_feed.shutdown)
    return app


# ── Public entry points ──────────────────────────────────────────


def serve_bundle(
    bundle_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    allow_remote: bool = False,
) -> None:
    """Serve the debugger UI for a bundle on disk.  Blocks the caller.

    ``allow_remote=True`` is required to bind a non-loopback ``host``;
    otherwise the server refuses non-loopback addresses with a clear
    error.  Bundles can contain transcripts, audio, and provider
    versions, so default to loopback-only.
    """
    _check_host(host, allow_remote)
    source = _bundle_source(bundle_path)
    _serve(source, host=host, port=port, open_browser=open_browser, allow_remote=allow_remote)


def serve_run_bundle(
    bundle: RunBundle,
    *,
    label: str = "bundle",
    annotate_path: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    allow_remote: bool = False,
) -> None:
    """Serve the debugger UI for an already loaded :class:`RunBundle`.

    This is useful for SQLite journals loaded through
    :meth:`RunBundle.from_partial_journal`, where there is no ZIP bundle path
    for :func:`serve_bundle` to reopen.
    """
    _check_host(host, allow_remote)
    source = _run_bundle_source(
        bundle,
        label=label,
        annotate_path=Path(annotate_path) if annotate_path is not None else None,
    )
    _serve(source, host=host, port=port, open_browser=open_browser, allow_remote=allow_remote)


def serve_session(
    session: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    in_thread: bool = False,
    allow_remote: bool = False,
) -> threading.Thread | None:
    """Serve the debugger UI for a live :class:`Session`.

    Blocks the caller unless ``in_thread`` is set, in which case the
    server runs on a background daemon thread and the started
    :class:`threading.Thread` is returned so the caller can join later.
    """
    _check_host(host, allow_remote)
    source = _exportable_session_source(session)
    return _serve_blocking_or_threaded(
        source,
        host=host,
        port=port,
        open_browser=open_browser,
        in_thread=in_thread,
        allow_remote=allow_remote,
        thread_name="easycat-debugger",
    )


def serve_dev_registry(
    registry: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    in_thread: bool = False,
    allow_remote: bool = False,
) -> threading.Thread | None:
    """Serve the dev debugger UI backed by a live :class:`SessionIndex`.

    Unlike :func:`serve_session` (one fixed session), this serves a session
    *selector* over every session the process registers, so a browser/websocket
    server fanning out many concurrent sessions exposes one UI for all of them.
    Loopback-only by default (the journal can carry transcripts/audio); a
    non-loopback bind requires ``allow_remote=True``.

    Blocks the caller unless ``in_thread`` is set, in which case the server runs
    on a background daemon thread and the started thread is returned.
    """
    _check_host(host, allow_remote)
    # The app builds its own live proxy source from the registry; pass an empty
    # placeholder source so the (registry-driven) proxy takes over.
    source = _empty_dev_source()
    return _serve_blocking_or_threaded(
        source,
        host=host,
        port=port,
        open_browser=open_browser,
        in_thread=in_thread,
        allow_remote=allow_remote,
        registry=registry,
        thread_name="easycat-dev-debugger",
    )


def _serve_blocking_or_threaded(
    source: DebuggerSource,
    *,
    host: str,
    port: int,
    open_browser: bool,
    in_thread: bool,
    allow_remote: bool,
    thread_name: str,
    registry: Any | None = None,
) -> threading.Thread | None:
    """Serve on this thread, or on a started daemon thread that is returned."""
    if not in_thread:
        # Synchronous serve: bind happens inside ``_serve`` → ``run_app`` and a
        # collision raises here on the calling thread already. The browser opens
        # only after that bind succeeds (handled inside ``_serve``).
        _serve(
            source,
            host=host,
            port=port,
            open_browser=open_browser,
            allow_remote=allow_remote,
            registry=registry,
        )
        return None

    # Probe-bind on the calling thread *before* starting the daemon so a
    # port-in-use collision surfaces synchronously to the caller instead of
    # exploding inside the thread after we've returned. Only after the probe
    # succeeds do we open the browser — a session whose bind fails must open
    # no tab.
    _probe_bind(host, port)
    thread = threading.Thread(
        target=_serve,
        args=(source,),
        kwargs={
            "host": host,
            "port": port,
            # The probe above already confirmed the port is free and we open the
            # browser here; the threaded serve must not open it a second time.
            "open_browser": False,
            "allow_remote": allow_remote,
            # aiohttp's default signal handling uses ``signal.set_wakeup_fd``,
            # which only works on the main thread — installing it from a
            # daemon thread raises ``RuntimeError`` and kills the server
            # before it answers a single request.
            "handle_signals": False,
            "registry": registry,
        },
        daemon=True,
        name=thread_name,
    )
    thread.start()
    if open_browser:
        _open_browser(f"http://{host}:{port}/")
    return thread


def _probe_bind(host: str, port: int) -> None:
    """Bind ``(host, port)`` once and release it so collisions surface here.

    ``serve_session(..., in_thread=True)`` runs ``web.run_app`` on a daemon
    thread, so a port-already-in-use ``OSError`` would otherwise fire *after*
    ``serve_session`` has already returned — an unhandled exception in a
    background thread that the autolaunch try/except can never catch, and a
    browser tab that was already opened. Probing the bind synchronously before
    the server thread starts (and before any ``webbrowser.open``) lets the
    failure propagate to the caller. There is an inherent TOCTOU window between
    this probe and the server's own bind, but for the loopback dev-debugger the
    common "second concurrent session, same port" case is caught cleanly.

    The probe only runs for loopback hosts and binds an explicit loopback IP —
    never all-interfaces (``0.0.0.0``/``""``). A non-loopback bind is an
    explicit ``allow_remote`` opt-in (already vetted by ``_check_host``); we
    skip the pre-probe there and let ``run_app`` surface any bind error.
    """
    if host not in _LOOPBACK_HOSTS:
        return
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    # Bind a concrete loopback address (not the caller's string, which static
    # analysis cannot prove is loopback) so the probe can never bind to all
    # interfaces; this still detects a same-port collision with another local
    # server.
    bind_host = "::1" if family == socket.AF_INET6 else "127.0.0.1"
    probe = socket.socket(family, socket.SOCK_STREAM)
    try:
        # No SO_REUSEADDR: we want this probe to fail loudly when the port is
        # already taken by another live server, mirroring what run_app sees.
        probe.bind((bind_host, port))
    finally:
        probe.close()


def _check_host(host: str, allow_remote: bool) -> None:
    """Refuse non-loopback hosts unless the caller explicitly opts in.

    The debugger surfaces journals (which can contain transcripts and
    audio) and the artifact endpoint serves bytes by ref — exposing
    that to the local network without auth is dangerous by default.
    """
    if host in _LOOPBACK_HOSTS:
        return
    if not allow_remote:
        raise RuntimeError(
            f"Refusing to bind debugger to non-loopback host {host!r} without "
            "allow_remote=True. The debugger has no auth — see docstring."
        )
    logger.warning(
        "Debugger UI bound to non-loopback host %s with allow_remote=True. "
        "Anyone who can reach this address can read your journals.",
        host,
    )


def _open_browser(url: str) -> None:
    """Best-effort ``webbrowser.open`` that never raises into the caller."""
    try:
        webbrowser.open(url)
    except Exception:  # pragma: no cover - depends on env
        logger.debug("Could not open browser automatically", exc_info=True)


def _serve(
    source: DebuggerSource,
    *,
    host: str,
    port: int,
    open_browser: bool,
    allow_remote: bool,
    handle_signals: bool = True,
    registry: Any | None = None,
) -> None:
    _ensure_aiohttp()
    from aiohttp import web

    # Probe-bind before building the app or opening any browser tab so a port
    # collision in the synchronous-serve path raises here (before
    # ``webbrowser.open``) instead of popping a tab that points at a server
    # that never came up.
    _probe_bind(host, port)
    app = _make_app(source, allow_remote=allow_remote, registry=registry)
    url = f"http://{host}:{port}/"
    logger.info("EasyCat debugger UI serving on %s (source=%s)", url, source.label)
    if open_browser:
        _open_browser(url)
    web.run_app(app, host=host, port=port, print=None, handle_signals=handle_signals)


# ── Async-friendly variant for callers already inside an event loop ─


async def run_app_async(
    source: DebuggerSource,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_remote: bool = False,
) -> Any:
    """Start the debugger app inside an existing asyncio loop.

    Returns the ``aiohttp`` ``AppRunner`` so the caller can ``cleanup``
    it during shutdown.  Useful for unit tests that need to drive the
    server from inside a pytest-asyncio test.
    """
    _ensure_aiohttp()
    from aiohttp import web

    _check_host(host, allow_remote)
    app = _make_app(source, allow_remote=allow_remote)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    await site.start()
    return runner


__all__ = [
    "DebuggerSource",
    "run_app_async",
    "serve_bundle",
    "serve_dev_registry",
    "serve_run_bundle",
    "serve_session",
]
