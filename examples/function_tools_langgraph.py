"""Function-calling tools — LangGraph (``create_react_agent``).

Two tools (``get_weather`` and ``get_time``) wired through
``langgraph.prebuilt.create_react_agent`` with an ``InMemorySaver``
checkpointer. ``auto_adapt_agent()`` routes the compiled graph through
:class:`LangGraphBridge`, which surfaces each node transition as a
``workflow_node`` cursor and each ``checkpoint_id`` as a state
snapshot. For tools that drive the call (end, transfer, DTMF) see
``session_actions_langgraph.py``.

Setup: export OPENAI_API_KEY=...; uv sync --extra quickstart --extra langgraph --group dev
       uv pip install langchain-openai
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/function_tools_langgraph.py
       uv run --env-file .env python examples/function_tools_langgraph.py  # if keys live in .env
"""

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from langchain_core.tools import tool
    from langchain_openai import ChatOpenAI
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.prebuilt import create_react_agent
except ImportError as exc:
    raise SystemExit(
        "LangGraph is required. For an app, run: "
        "uv add 'easycat[quickstart,langgraph]' langchain-openai. In this repo, run: "
        "uv sync --extra quickstart --extra langgraph --group dev; uv pip install langchain-openai"
    ) from exc

from easycat.config import EasyConfig
from easycat.helpers import run


@tool
def get_weather(city: str) -> str:
    """Return the current weather for a city."""
    return f"In {city} it is 18°C and partly cloudy."


@tool
def get_time(timezone_name: str = "UTC") -> str:
    """Return the current wall-clock time in the named IANA timezone."""
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return f"Unknown timezone: {timezone_name}."
    return f"It is {datetime.now(tz).strftime('%H:%M')} {timezone_name}."


graph = create_react_agent(
    ChatOpenAI(model="gpt-5.5"),
    tools=[get_weather, get_time],
    prompt=(
        "You are a helpful voice assistant. "
        "Use get_weather for weather questions and get_time for time. "
        "Speak conversationally — you are talking, not writing."
    ),
    checkpointer=InMemorySaver(),
)

run(EasyConfig.mic(agent=graph))
