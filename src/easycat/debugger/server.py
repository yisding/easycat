"""Serve the debugger page for a recording, a running session, or every session in dev mode.

The page (``static/index.html``) asks these addresses:

- ``GET  /api/manifest``              — what is shown, and what can be done with it
- ``GET  /api/records``               — journal records, with filters, search and paging
- ``GET  /api/turns``                 — the records of each turn, counted
- ``GET  /api/timeline``              — when each stage of each turn ran
- ``GET  /api/transcript``            — what the caller and the bot said
- ``GET  /api/issues``                — what went wrong, the worst first
- ``GET  /api/artifact/<ref>``        — the bytes of one artifact
- ``GET  /api/audio/concat/<turn>``   — the audio of a turn as WAV (``?track=tts|mic|…``)
- ``GET  /api/audio/waveform/<turn>`` — a picture of it (``?track=…&w=…&h=…``)
- ``GET  /api/aec/<turn>``            — how well the echo canceller worked
- ``POST /api/aec/<turn>/vad-whatif`` — what another VAD threshold would have found
- ``POST /api/replay``                — the records in order, with the size of their audio
- ``POST /api/export``                — a bundle of everything, or of one turn (``?turn=``)
- ``POST /api/annotate``              — save the verdict of a reviewer about a turn
- ``GET  /api/annotations``           — the saved verdicts
- ``GET  /ws``                        — news of a running session
- ``GET  /api/dev/sessions``, ``GET /api/dev/overview``, ``POST /api/dev/select`` — the
  sessions of this process, in dev mode
"""

from __future__ import annotations

import errno
import logging
import os
import socket
import threading
import webbrowser
from pathlib import Path
from typing import TYPE_CHECKING, Any

from easycat._internal.extras import install_hint
from easycat._internal.net import is_loopback_host
from easycat.bundles.bundle import RunBundle
from easycat.debugger._audio_routes import AudioRoutes
from easycat.debugger._bundle_routes import BundleRoutes
from easycat.debugger._core_routes import CoreRoutes
from easycat.debugger._dev_routes import DevRoutes, PickedSession
from easycat.debugger._live_feed import LiveFeed
from easycat.debugger._origin_guard import make_origin_guard
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import DebuggerSource, RecordingSource, SessionSource

if TYPE_CHECKING:
    from easycat.debugger.session_registry import SessionIndex
    from easycat.session import Session

logger = logging.getLogger(__name__)


def serve_bundle(
    bundle_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    allow_remote: bool = False,
) -> None:
    """Serve the page for a bundle file, until Ctrl+C.

    The page shows what was said, and it asks nobody for a password. So another *host* than
    this computer needs ``allow_remote=True``.
    """
    path = Path(bundle_path)
    serve_run_bundle(
        RunBundle.load(path),
        label=path.name,
        annotate_path=path,
        host=host,
        port=port,
        open_browser=open_browser,
        allow_remote=allow_remote,
    )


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
    """Serve the page for a loaded bundle, such as one from :meth:`RunBundle.from_partial_journal`.

    The verdicts of a reviewer are saved next to *annotate_path*. Without it the page has no
    buttons for them.
    """
    source = RecordingSource(
        bundle, label=label, annotate_path=Path(annotate_path) if annotate_path else None
    )
    _serve(source, host=host, port=port, open_browser=open_browser, allow_remote=allow_remote)


def serve_session(
    session: Session,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    in_thread: bool = False,
    allow_remote: bool = False,
) -> threading.Thread | None:
    """Serve the page for a running session.

    With ``in_thread=True`` this returns at once, with the daemon thread that serves the page.
    """
    return _serve(
        SessionSource(session),
        host=host,
        port=port,
        open_browser=open_browser,
        in_thread=in_thread,
        allow_remote=allow_remote,
    )


def serve_live_sessions(
    sessions: SessionIndex, *, host: str, port: int, open_browser: bool
) -> threading.Thread | None:
    """Serve one page for all *sessions* on another thread, for dev mode."""
    return _serve(
        PickedSession(sessions), host=host, port=port, open_browser=open_browser, in_thread=True
    )


def _serve(
    source: DebuggerSource,
    *,
    host: str,
    port: int,
    open_browser: bool,
    in_thread: bool = False,
    allow_remote: bool = False,
) -> threading.Thread | None:
    _check_host(host, allow_remote)
    app = _make_app(source, allow_remote=allow_remote)
    from aiohttp import web

    # The other thread could only log that the port is taken, and the browser would show the
    # page of whoever has it.
    if not port_is_free(host, port):
        raise OSError(errno.EADDRINUSE, f"Port {port} of {host} is already in use")
    url = f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"
    logger.info("The debugger shows %s on %s", source.label, url)

    def run() -> None:
        # Python handles signals only on the main thread.
        web.run_app(app, host=host, port=port, print=None, handle_signals=not in_thread)

    thread = None
    if in_thread:
        thread = threading.Thread(target=run, daemon=True, name="easycat-debugger")
        thread.start()
    if open_browser:
        _open_browser(url)
    if thread is None:
        run()
    return thread


def _make_app(source: DebuggerSource, *, allow_remote: bool = False) -> Any:
    try:
        from aiohttp import web
    except ImportError as exc:
        raise RuntimeError(f"The debugger needs aiohttp. {install_hint('debugger')}") from exc

    live_feed = LiveFeed(source, web=web)
    groups: list[RouteGroup] = [
        CoreRoutes(source, web=web),
        AudioRoutes(source, web=web),
        BundleRoutes(source, web=web),
        live_feed,
    ]
    if isinstance(source, PickedSession):
        groups.append(DevRoutes(source, web=web))

    app = web.Application(middlewares=[make_origin_guard(web, allow_remote=allow_remote)])
    for group in groups:
        app.add_routes(group.route_table())
    app.on_shutdown.append(live_feed.shutdown)
    return app


def _check_host(host: str, allow_remote: bool) -> None:
    if is_loopback_host(host):
        return
    if not allow_remote:
        raise RuntimeError(
            f"Refusing to bind debugger to non-loopback host {host!r}: it asks nobody for a "
            "password. Pass allow_remote=True if everybody who can reach this address may read "
            "and hear the calls."
        )
    logger.warning(
        "The debugger is open on %s. Everybody who can reach it can read and hear the calls.", host
    )


def port_is_free(host: str, port: int) -> bool:
    """Return whether a server can listen on the port."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        if os.name == "posix":
            # As the server does it: a port that was closed a moment ago counts as free.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        logger.debug("Could not open the browser", exc_info=True)


__all__ = ["serve_bundle", "serve_run_bundle", "serve_session"]
