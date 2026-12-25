"""Chapter 1 — Run one VoiceApp in four runtime modes.

Dependencies:
    uv sync --extra quickstart --extra browser --extra twilio --group dev
    OPENAI_API_KEY (not needed for inspect)
    TWILIO_STREAM_URL and TWILIO_AUTH_TOKEN (twilio mode only)

Preflight:
    uv run easycat doctor
    uv run easycat doctor --json
    uv run easycat doctor --env-file .env
    uv run easycat doctor --env-file .env --json

Run:
    uv run python docs/using-easycat/01-runtime-modes/main.py inspect
    uv run python docs/using-easycat/01-runtime-modes/main.py local
    uv run python docs/using-easycat/01-runtime-modes/main.py browser
    uv run python docs/using-easycat/01-runtime-modes/main.py websocket
    uv run python docs/using-easycat/01-runtime-modes/main.py twilio
    If keys live in .env, add `--env-file .env` after `uv run`.
"""

from __future__ import annotations

import argparse
from typing import Literal, cast

from easycat import VoiceApp

Mode = Literal["local", "browser", "websocket", "twilio"]
Command = Literal["inspect"] | Mode
MODES: tuple[Mode, ...] = ("local", "browser", "websocket", "twilio")


def parse_command() -> Command:
    parser = argparse.ArgumentParser(description="Run one VoiceApp in another mode.")
    parser.add_argument("mode", choices=("inspect", *MODES))
    return cast(Command, parser.parse_args().mode)


def build_app() -> VoiceApp:
    try:
        from agents import Agent  # type: ignore[import-untyped]
    except ImportError as exc:
        raise SystemExit(
            "This chapter needs the quickstart dependencies. Run "
            "`uv sync --extra quickstart --extra browser --extra twilio --group dev`."
        ) from exc

    agent = Agent(
        name="feature-guide",
        instructions="Answer in one or two friendly sentences.",
    )
    return VoiceApp(agent)


def inspect_modes(app: VoiceApp) -> None:
    """Show what EasyCat changes per mode, without opening a device or a socket."""
    row = "{:<11}{:<36}{:<28}{}".format
    print(row("mode", "voice", "EasyCat echo cancellation", "smart turn"))
    for mode in ("local", "browser", "websocket", "twilio", "telnyx"):
        parts = app.check(mode).parts
        print(row(mode, parts["tts"], parts["echo_cancellation"], parts["smart_turn"]))


def main() -> None:
    mode = parse_command()
    app = build_app()
    if mode == "inspect":
        inspect_modes(app)
    else:
        app.run(mode)


if __name__ == "__main__":
    main()
