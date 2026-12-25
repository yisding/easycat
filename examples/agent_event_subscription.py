"""Subscribe to agent + tool-call events at the session level.

``Session.on`` attaches handlers for the agent's streaming text and every
tool call. Reuses the weather/time tools so tool events actually fire.

Setup: export OPENAI_API_KEY=...; uv sync --extra quickstart --group dev
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/agent_event_subscription.py
       uv run --env-file .env python examples/agent_event_subscription.py  # if keys live in .env
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from agents import Agent, function_tool  # type: ignore[import-untyped]
except ImportError as exc:
    raise SystemExit(
        "openai-agents is required. For an app, run: "
        "uv add 'easycat[quickstart]'. In this repo, run: uv sync --extra quickstart --group dev"
    ) from exc

from easycat.config import EasyConfig, create_session
from easycat.events import (
    AgentDelta,
    AgentFinal,
    ToolCallDelta,
    ToolCallResult,
    ToolCallStarted,
)
from easycat.helpers import run_session


@function_tool
def get_weather(city: str) -> str:
    """Return the current weather for a city."""
    return f"In {city} it is 18°C and partly cloudy."


@function_tool
def get_time(timezone_name: str = "UTC") -> str:
    """Return the current wall-clock time in the named IANA timezone."""
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return f"Unknown timezone: {timezone_name}."
    return f"It is {datetime.now(tz).strftime('%H:%M')} {timezone_name}."


def main() -> None:
    session = create_session(
        EasyConfig.mic(
            agent=Agent(
                name="assistant",
                instructions=(
                    "You are a helpful voice assistant. "
                    "Use get_weather for weather and get_time for time."
                ),
                tools=[get_weather, get_time],
            ),
        )
    )

    session.on(AgentDelta, lambda e: print(f"[agent delta] {e.text!r}"))
    session.on(AgentFinal, lambda e: print(f"[agent final] {e.text!r}"))
    session.on(ToolCallStarted, lambda e: print(f"[tool started] {e.tool_name} ({e.call_id})"))
    session.on(ToolCallDelta, lambda e: print(f"[tool delta] {e.call_id} {e.delta!r}"))
    session.on(ToolCallResult, lambda e: print(f"[tool result] {e.call_id} {e.result!r}"))

    run_session(session)


if __name__ == "__main__":
    main()
