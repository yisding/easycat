"""Dev mode: the debugger page opens by itself and shows every session of this process.

``EASYCAT_DEV=1`` or ``app.run(dev=True)`` turns it on. Without it nothing opens, also not
with ``debug="full"``.

The page is only for this computer. It does not open in CI, under pytest or without a terminal.
``EASYCAT_DEBUGGER_DISABLE=1`` keeps it closed, and ``EASYCAT_DEBUGGER_OPEN_BROWSER=0`` serves
it without a browser tab. It needs the extra ``easycat[debugger]``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import TYPE_CHECKING

from easycat._internal.env import is_interactive_terminal, is_truthy
from easycat.debugger.server import port_is_free, serve_live_sessions
from easycat.debugger.session_registry import live_sessions

if TYPE_CHECKING:
    from easycat.session import Session

logger = logging.getLogger(__name__)

_HOST = "127.0.0.1"
# A second bot on this computer takes the next free port.
_PORTS = range(8765, 8776)

_lock = threading.Lock()
# Whether new sessions go into the list, and whether the page was opened. ``app.run(dev=True)``
# has no environment variable that says so later.
_listing = False
_opened = False


def dev_mode_opted_in() -> bool:
    return is_truthy(os.getenv("EASYCAT_DEV"))


def arm_dev_session(session: Session) -> None:
    """Put a new session in the list of the page until it ends, in dev mode."""
    if not (_listing or dev_mode_opted_in()):
        return
    registry_id = live_sessions.register(session)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # It leaves the list when the program lets go of it.
    scope = session._runtime_scope
    task = scope.create_task("debugger_dev_watcher", _forget_at_the_end(session, registry_id))
    task.add_done_callback(scope.discard)


async def _forget_at_the_end(session: Session, registry_id: str) -> None:
    try:
        await session.wait_ended()
    finally:
        live_sessions.unregister(registry_id)


def maybe_launch_dev_registry_ui(*, dev: bool = False) -> None:
    """Open the page, once in this process, when *dev* or ``EASYCAT_DEV`` asks for it.

    It opens before the first session exists. Where it stays closed, the sessions are still
    listed.
    """
    global _listing, _opened
    if not (dev or dev_mode_opted_in()):
        return
    _listing = True
    if (
        os.getenv("PYTEST_CURRENT_TEST")
        or is_truthy(os.getenv("EASYCAT_DEBUGGER_DISABLE"))
        or not is_interactive_terminal()
    ):
        return
    with _lock:
        if _opened:
            return
        port = _dev_port()
        if port is None:
            logger.warning(
                "The debugger did not open: ports %d to %d are taken", _PORTS[0], _PORTS[-1]
            )
            return
        _opened = True
    _launch_dev_ui(port=port)


def _dev_port() -> int | None:
    """Return the port of ``EASYCAT_DEV_DEBUGGER_PORT``, or else the first free one."""
    wanted = os.getenv("EASYCAT_DEV_DEBUGGER_PORT", "")
    if wanted.isdecimal() and 1 <= int(wanted) <= 65535:
        return int(wanted)
    return next((port for port in _PORTS if port_is_free(_HOST, port)), None)


def _launch_dev_ui(*, port: int) -> None:
    """Serve the page on another thread. The bot runs on when that fails."""
    try:
        serve_live_sessions(
            live_sessions,
            host=_HOST,
            port=port,
            open_browser=is_truthy(os.getenv("EASYCAT_DEBUGGER_OPEN_BROWSER") or "1"),
        )
    except (OSError, RuntimeError) as error:
        logger.warning("The debugger did not open: %s", error)
    except Exception:
        logger.exception("The debugger did not open")
