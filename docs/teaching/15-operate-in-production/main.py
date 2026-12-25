"""Chapter 15 — operate in production.

Run one live call the way a server runs many: one `VoiceApp` describes the bot, each call
gets a session of its own, and a `SessionManager` holds the sessions while the calls last.
Afterwards the journal can still be read, so the script counts what happened, saves a
bundle, and prints the commands that open it.

Dependencies:
    uv sync --extra quickstart --group dev
    export OPENAI_API_KEY=...    # or add `--env-file .env` after `uv run`
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import shlex
from pathlib import Path

from easycat import Session, SessionManager, VoiceApp
from easycat.events import AgentFinal, STTFinal
from easycat.journal import JournalRecordKind

RUNS_DIR = Path(__file__).parent / "runs"


def _display_path(path: Path) -> Path:
    return path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path


def reading_commands(bundle: Path) -> list[str]:
    """How to measure this recording, and how to open it in the browser debugger."""
    easycat = ["uv", "run", "easycat"]
    path = str(_display_path(bundle))
    return [
        shlex.join([*easycat, "latency", path]),
        shlex.join([*easycat, "debugger", "serve", path]),
    ]


def build_app() -> VoiceApp:
    """Describe the bot. A server does this once, when it starts."""
    from agents import Agent  # type: ignore[import-untyped]

    agent = Agent(
        name="assistant",
        instructions="You are a helpful voice assistant. Keep replies brief.",
    )
    # debug="full" would write the journal to disk, so that it survives a crash.
    return VoiceApp(agent, debug="light")


async def take_call(app: VoiceApp, manager: SessionManager) -> Session:
    """Serve one caller. A server does this for each of them, with a fresh session."""
    session = app.session("local")
    session.on(STTFinal, lambda event: print(f"You: {event.text}"))
    session.on(AgentFinal, lambda event: print(f"Bot: {event.text}"))
    print(f"Session {session.session_id} starts. Talk, and press Ctrl-C to stop.\n")
    with contextlib.suppress(asyncio.CancelledError):  # Ctrl-C
        await manager.run(session)
    return session


def report(session: Session) -> None:
    """Read the journal of a session that has stopped, and save it."""
    counts = collections.Counter(
        record.name for record in session.journal.read() if record.kind is JournalRecordKind.EVENT
    )
    print("\nThe call is over. Its most frequent events:")
    for name, count in counts.most_common(5):
        print(f"  {count:>4}  {name}")

    bundle = RUNS_DIR / f"ch15-{session.session_id}.bundle"
    RUNS_DIR.mkdir(exist_ok=True)
    session.export_debug_bundle(bundle)
    print(f"\nWrote {_display_path(bundle)}. Measure it, and look at it, with:")
    print(*(f"  {command}" for command in reading_commands(bundle)), sep="\n")


def main() -> None:
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY.")
    report(asyncio.run(take_call(build_app(), SessionManager())))


if __name__ == "__main__":
    main()
