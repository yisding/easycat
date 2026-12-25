"""Push-to-talk demo.

In ``TurnMode.PUSH_TO_TALK`` the ``TurnManager`` does not consult VAD
to start or end turns: the application calls ``session.start_turn()`` and
``session.end_turn()`` itself.  Useful for hardware push-to-talk buttons,
walkie-talkie UX, or mocked turns in tests.

In this mode ``app.run()`` reads Enter presses from stdin: press ``Enter``
to mark the start of a turn, then ``Enter`` again to mark the end.  Real
deployments would make the session with ``app.session()`` and wire the two
calls to a GPIO pin, a UI button, or a hotkey.

Setup:
  export OPENAI_API_KEY="..."
  uv sync --extra quickstart --group dev
  uv run easycat doctor
  uv run easycat doctor --env-file .env  # if keys live in .env
  uv run easycat doctor --env-file .env --json  # for parseable checks
  uv run python examples/push_to_talk.py
  uv run --env-file .env python examples/push_to_talk.py  # if keys live in .env
"""

from __future__ import annotations

from easycat import TurnMode, TurnTakingConfig, VoiceApp


def main() -> None:
    from agents import Agent  # type: ignore[import-untyped]

    agent = Agent(name="assistant", instructions="You are a helpful voice assistant.")
    app = VoiceApp(agent, turn_taking=TurnTakingConfig(mode=TurnMode.PUSH_TO_TALK))
    app.run()


if __name__ == "__main__":
    main()
