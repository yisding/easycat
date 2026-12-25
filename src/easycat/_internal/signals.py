"""Signal helpers shared by long-running EasyCat entry points."""

from __future__ import annotations

import asyncio
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType
from typing import Any

OSSignalHandler = Callable[[int, FrameType | None], Any] | int | None


def _try_install_signal_handler(
    loop: asyncio.AbstractEventLoop,
    sig: signal.Signals,
    callback: Callable[[], None],
) -> bool:
    try:
        loop.add_signal_handler(sig, callback)
    except (NotImplementedError, RuntimeError, ValueError):
        # NotImplementedError: ProactorEventLoop on Windows.
        # RuntimeError/ValueError: handler set off the main thread.
        return False
    return True


def _loop_handler_snapshot(
    loop: asyncio.AbstractEventLoop,
    sig: signal.Signals,
) -> tuple[Callable[..., Any], tuple[Any, ...]] | None:
    """Best-effort snapshot of an asyncio-owned handler before replacement.

    asyncio does not expose a public getter for callbacks registered through
    ``add_signal_handler``. CPython and compatible loops retain ``Handle``
    objects in ``_signal_handlers``; reading that registry lets an embedded
    EasyCat run restore a host callback instead of only restoring asyncio's
    low-level no-op OS handler. Other loops fall back to the OS-level snapshot.
    """
    registry = getattr(loop, "_signal_handlers", None)
    if not isinstance(registry, dict):
        return None
    handle = registry.get(sig)
    if handle is None or handle.cancelled():
        return None
    callback = getattr(handle, "_callback", None)
    args = getattr(handle, "_args", ())
    if not callable(callback) or not isinstance(args, tuple):
        return None
    return callback, args


def _restore_signal_handler(
    loop: asyncio.AbstractEventLoop,
    sig: signal.Signals,
    os_handler: OSSignalHandler,
    loop_handler: tuple[Callable[..., Any], tuple[Any, ...]] | None,
) -> None:
    """Best-effort restoration for one temporary signal registration."""
    try:
        loop.remove_signal_handler(sig)
    except (NotImplementedError, RuntimeError, ValueError):
        pass

    if loop_handler is not None:
        callback, args = loop_handler
        try:
            loop.add_signal_handler(sig, callback, *args)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
        else:
            return
    if os_handler is not None:
        try:
            signal.signal(sig, os_handler)
        except (OSError, RuntimeError, ValueError):
            pass


@contextmanager
def scoped_shutdown_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    stop_event: asyncio.Event,
    *,
    first_signal_only: bool = False,
) -> Iterator[bool]:
    """Let Ctrl+C and SIGTERM set ``stop_event``, and give the host its handlers back after.

    With ``first_signal_only``, the host's handlers are back as soon as one signal has
    arrived, so that a second Ctrl+C ends a shutdown that takes too long.

    The host may be a notebook, an ASGI server or a test that owns the event loop. Yields
    whether the loop took a handler: not on Windows, and not outside the main thread.
    """
    installed: list[
        tuple[
            signal.Signals,
            OSSignalHandler,
            tuple[Callable[..., Any], tuple[Any, ...]] | None,
        ]
    ] = []

    def restore() -> None:
        while installed:
            _restore_signal_handler(loop, *installed.pop())

    def stop_and_restore() -> None:
        stop_event.set()
        restore()

    on_signal = stop_and_restore if first_signal_only else stop_event.set
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            os_handler = signal.getsignal(sig)
        except (OSError, ValueError):
            os_handler = None
        loop_handler = _loop_handler_snapshot(loop, sig)
        if _try_install_signal_handler(loop, sig, on_signal):
            installed.append((sig, os_handler, loop_handler))

    try:
        yield bool(installed)
    finally:
        restore()
