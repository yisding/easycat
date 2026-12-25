"""``easycat demo`` shows one whole voice turn, without a key or a microphone."""

from __future__ import annotations

import asyncio
from pathlib import Path

from rich.markup import escape

from easycat._internal.env import data_root
from easycat.cli._errors import CommandError
from easycat.cli._output import stderr_console, stdout_console

_TIMEOUT_S = 15.0


def demo() -> None:
    """Run one scripted voice turn, without a key or a microphone.

    The caller, the speech and the answer are made up, but they go through the same steps as a
    real call: audio in, transcript, agent, speech, audio out. Nothing uses the network. The call
    is recorded, so you can try the other commands on it.
    """
    stderr_console.print(
        "Running one scripted turn through the full audio pipeline — no API keys."
    )
    recording = asyncio.run(_run())
    stdout_console.print(
        f"\nRecorded in {escape(str(recording))}\n"
        f"See where the time went: easycat show {escape(str(recording))}",
        highlight=False,
        soft_wrap=True,
    )


async def _run() -> Path:
    from easycat.events import AgentFinal, BotStoppedSpeaking, STTFinal
    from easycat.testing.scripted import ScriptedAgent, scripted_session

    session = scripted_session(
        ScriptedAgent(lambda text: f"You said: {text} That was one scripted turn — no API keys."),
        transcript="Hello, EasyCat!",
    )
    spoken = asyncio.Event()
    session.on(STTFinal, lambda event: _print_line("you (scripted)", event.text))
    session.on(AgentFinal, lambda event: _print_line("bot", event.text))
    session.on(BotStoppedSpeaking, lambda event: spoken.set())
    async with session:
        try:
            await asyncio.wait_for(spoken.wait(), _TIMEOUT_S)
        except TimeoutError:
            raise CommandError(
                f"The scripted turn did not end in {_TIMEOUT_S:.0f} s.", exit_code=1
            ) from None
    path = data_root() / "recordings" / f"demo-{session.session_id}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    session.export_debug_bundle(str(path))
    return path


def _print_line(speaker: str, text: str) -> None:
    stdout_console.print(f"{speaker}: {text}", markup=False, highlight=False)
