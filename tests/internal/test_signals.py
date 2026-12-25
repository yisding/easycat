"""Ctrl+C and SIGTERM end a bot, and the program around it gets its handlers back."""

from __future__ import annotations

import asyncio
import signal

from easycat._internal.signals import create_shutdown_event, scoped_shutdown_signal_handlers


async def test_the_host_handles_its_signals_again_afterwards() -> None:
    loop = asyncio.get_running_loop()
    host_loop, host_process, stop = asyncio.Event(), asyncio.Event(), asyncio.Event()
    before = signal.signal(signal.SIGTERM, lambda *_: host_process.set())
    loop.add_signal_handler(signal.SIGINT, host_loop.set)
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            stop.clear()
            with scoped_shutdown_signal_handlers(loop, stop) as installed:
                assert installed
                signal.raise_signal(sig)
                await asyncio.wait_for(stop.wait(), timeout=5)
        assert not host_loop.is_set()
        assert not host_process.is_set()

        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(host_loop.wait(), timeout=5)
        assert host_process.is_set()
    finally:
        loop.remove_signal_handler(signal.SIGINT)
        signal.signal(signal.SIGTERM, before)


async def test_a_shutdown_event_is_set_by_a_signal() -> None:
    stop = create_shutdown_event()
    try:
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(stop.wait(), timeout=5)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().remove_signal_handler(sig)
