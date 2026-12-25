"""Chapter 15 — operate in production.

Run one live call the way a server runs many: a ``SessionManager`` starts the session,
holds it under a key while the call lasts, and stops it when the call ends. Afterwards the
journal can still be read, so the script counts what happened, saves a bundle, and prints
the commands that open it.

Dependencies:
    uv sync --extra quickstart --group dev
    export OPENAI_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import time
from pathlib import Path

from easycat import SessionManager
from easycat.bundles import export_debug_bundle
from easycat.config import EasyConfig, create_session
from easycat.helpers import attach_runtime_feedback, wait_for_shutdown_signal
from easycat.journal import JournalRecordKind
from easycat.transports import LocalTransportConfig

RUNS_DIR = Path(__file__).parent / "runs"


def _display_path(path: Path) -> Path:
    try:
        return path.relative_to(Path.cwd())
    except ValueError:
        return path


def measurement_commands(path: Path) -> tuple[str, str]:
    """The two `easycat latency` commands that read this recording."""
    base = ["uv", "run", "easycat", "latency", str(_display_path(path))]
    return (
        shlex.join(base),
        shlex.join([*base, "--json"]),
    )


def debugger_command(path: Path, *, port: int = 8765) -> str:
    """The command that opens this recording in the browser debugger."""
    return shlex.join(
        [
            "uv",
            "run",
            "easycat",
            "debugger",
            "serve",
            str(_display_path(path)),
            "--port",
            str(port),
        ]
    )


def build_session():
    """Build a fresh session. A server calls this once per call and never reuses one."""
    from agents import Agent  # type: ignore[import-untyped]

    config = EasyConfig(
        agent=Agent(
            name="assistant",
            instructions="You are a helpful voice assistant. Keep replies brief.",
        ),
        transport=LocalTransportConfig(),
        stt="openai-realtime",
        tts="openai",
        debug="light",  # "full" writes the journal to disk, so it survives a crash
    )
    return create_session(config)


async def main() -> None:
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY.")

    # A server has one manager and many connections. Here there is one microphone, so
    # there is one key.
    manager: SessionManager[str] = SessionManager()
    session = build_session()
    attach_runtime_feedback(session)

    session_key = f"local-{int(time.time())}"
    async with manager.connection(session_key, session):
        print(f"Session {session_key!r} started via SessionManager.")
        print("Talk. Ctrl-C to stop.\n")
        try:
            await wait_for_shutdown_signal(session)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
    # Leaving the block stopped the session and freed its key.
    print("Session stopped; manager released the slot.")

    # The live resources are closed, but the journal stays readable.
    assert session.journal is not None
    records = session.journal.read()
    counts: dict[str, int] = {}
    for rec in records:
        if rec.kind is not JournalRecordKind.EVENT:
            continue
        counts[rec.name] = counts.get(rec.name, 0) + 1
    print("\nPost-stop event counts (top 5):")
    for name, n in sorted(counts.items(), key=lambda kv: -kv[1])[:5]:
        print(f"  {n:>4}  {name}")

    RUNS_DIR.mkdir(exist_ok=True)
    bundle_path = RUNS_DIR / f"ch15-{session_key}.bundle"
    export_debug_bundle(session, bundle_path, overwrite=True)
    print(f"\nWrote bundle → {_display_path(bundle_path)}")
    human_command, json_command = measurement_commands(bundle_path)
    print("Measure it with:")
    print(f"  {human_command}")
    print(f"  {json_command}")

    print("\nOpen the debugger UI on this bundle:")
    print(f"  {debugger_command(bundle_path)}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
