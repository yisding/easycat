"""Keep a bot running until the conversation is over or somebody stops it."""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from easycat._internal.env import is_truthy
from easycat._internal.signals import scoped_shutdown_signal_handlers
from easycat._launch import places, terminal
from easycat.errors import EasyConfigError
from easycat.server._open_session import open_session
from easycat.server.config import ServerConfig
from easycat.session.turn_manager import TurnMode

if TYPE_CHECKING:
    from easycat.app import AppCheck, PerSession, VoiceApp
    from easycat.session import Session
    from easycat.transports.local import LocalTransportConfig


def run(
    app: VoiceApp,
    place: Any,
    *,
    per_session: PerSession | None,
    feedback: terminal.Feedback,
    dev: bool | None,
) -> None:
    """Own the process: its event loop, its signals, its log output and its terminal."""
    if _is_loop_running():
        raise RuntimeError(
            "app.run() starts an event loop, and one is running already. "
            "Use `await app.serve(...)` here."
        )
    terminal.show_logs()
    launch = _prepare(app, place, per_session=per_session, feedback=feedback, dev=dev)

    def announce() -> None:
        if feedback != "off" and not terminal.is_quiet():
            terminal.say(_banner(launch.check, place))

    async def until_signal() -> None:
        stop = asyncio.Event()
        # At the first Ctrl+C a server lets the bot finish its sentences. The second one
        # cuts them off, because by then the signals are back to normal.
        with scoped_shutdown_signal_handlers(
            asyncio.get_running_loop(), stop, first_signal_only=True
        ):
            await _run_until(stop, launch, on_ready=announce)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(until_signal())


async def serve(
    app: VoiceApp,
    place: Any,
    *,
    per_session: PerSession | None,
    stop: asyncio.Event | None,
    feedback: terminal.Feedback,
    dev: bool | None,
) -> None:
    """Run in the event loop of somebody else's program, which keeps everything else."""
    launch = _prepare(app, place, per_session=per_session, feedback=feedback, dev=dev)
    await _run_until(stop or asyncio.Event(), launch, on_ready=lambda: None)


@dataclass(frozen=True)
class _Launch:
    """An app that has everything it needs, and how to run it."""

    app: VoiceApp
    place: Any
    per_session: PerSession | None
    show_transcript: bool
    dev: bool
    check: AppCheck


def _prepare(
    app: VoiceApp,
    place: Any,
    *,
    per_session: PerSession | None,
    feedback: terminal.Feedback,
    dev: bool | None,
) -> _Launch:
    """Check the app, and raise what stops it before anything is opened."""
    if place == places.TEXT and per_session is not None:
        raise EasyConfigError(
            "per_session= gets the transport of a caller, and a text chat has none. "
            'Change the app with app.replace(...), or use app.session("text").'
        )
    if dev is None:
        dev = is_truthy(os.getenv("EASYCAT_DEV"))
    if dev and app.debug == "light":
        app = app.replace(debug="full")  # The debugger can show more of it.
    show_transcript = terminal.wants_transcript(feedback)
    check = app.check(place, per_session=per_session)
    check.raise_for_problems()
    return _Launch(app, place, per_session, show_transcript, dev, check)


async def _run_until(
    stop: asyncio.Event, launch: _Launch, *, on_ready: Callable[[], None]
) -> None:
    """Run the bot until it is over or ``stop`` is set.

    ``on_ready`` is called once, when people can talk to the bot.
    """
    app, place = launch.app, launch.place
    if place == places.TEXT:
        await _chat(app, stop, on_ready)
        return
    if launch.dev:
        from easycat.debugger.dev import maybe_launch_dev_registry_ui

        maybe_launch_dev_registry_ui(dev=True)
    if isinstance(place, ServerConfig):
        await places.server_for(place).serve(
            app,
            place,
            per_session=launch.per_session,
            stop=stop,
            show_transcript=launch.show_transcript,
            on_ready=on_ready,
        )
        return
    session = await _local_session(app, place, launch.per_session)
    if launch.show_transcript:
        terminal.print_transcript(session)
    await _talk(app, session, stop, on_ready)


async def _chat(app: VoiceApp, stop: asyncio.Event, on_ready: Callable[[], None]) -> None:
    async with app.session("text") as session:
        on_ready()
        await _first_of(terminal.chat(session, greeting=app.greeting), stop.wait())


async def _local_session(
    app: VoiceApp, place: LocalTransportConfig, per_session: PerSession | None
) -> Session:
    if per_session is None:
        return app.session(place)
    from easycat.transports.local import LocalTransport

    return await open_session(app, per_session, LocalTransport(place))


async def _talk(
    app: VoiceApp, session: Session, stop: asyncio.Event, on_ready: Callable[[], None]
) -> None:
    async with session:
        on_ready()
        waits: list[Awaitable[Any]] = [session.wait_ended(), stop.wait()]
        if app.turn_taking.mode is TurnMode.PUSH_TO_TALK:
            from easycat.session.push_to_talk import run_stdin_push_to_talk

            waits.append(run_stdin_push_to_talk(session, print_fn=terminal.say))
        await _first_of(*waits)


async def _first_of(*waits: Awaitable[Any]) -> None:
    """Return as soon as one of these is done, and cancel the others. Raise its error."""
    tasks = [asyncio.ensure_future(wait) for wait in waits]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        task.result()


def _banner(check: AppCheck, place: Any) -> str:
    """Say what is running and how to reach it."""
    parts = check.parts
    if place == places.TEXT:
        return f"Chat with {parts['agent'].removesuffix('()')}. An empty line ends the chat."
    line = f"{parts['stt']} -> {parts['agent']} -> {parts['tts']}"
    if isinstance(place, ServerConfig):
        return f"{line}\n{place.ready_message()}\nPress Ctrl+C to stop."
    return f"{line}\nTalk to the bot. Press Ctrl+C to stop."


def _is_loop_running() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True
