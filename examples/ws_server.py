"""WebSocket server example for EasyCat.

Setup:
  export OPENAI_API_KEY="..."
  uv sync --extra openai --extra openai-agents --group dev
  uv run easycat doctor
  uv run easycat doctor --env-file .env  # if keys live in .env
  uv run easycat doctor --env-file .env --json  # for parseable checks
  uv run python examples/ws_server.py
  uv run --env-file .env python examples/ws_server.py  # if keys live in .env

Connect clients streaming raw PCM16 audio to ws://localhost:8765.
For non-local deployments, set EASYCAT_SERVE_TOKEN and send it as:
  Authorization: Bearer <token>
The bundled browser client cannot set that header. For a loopback-only demo,
set EASYCAT_WS_ALLOW_QUERY_TOKEN=1 and pass ?token=<token> in its URL.
"""

import os

from easycat import require_env
from easycat.config import EasyConfig
from easycat.server import run_websocket_config_server


def _allow_query_token_from_env() -> bool:
    """Return the explicit browser-demo opt-in; secure header auth stays default."""
    return os.getenv("EASYCAT_WS_ALLOW_QUERY_TOKEN", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def main() -> None:
    require_env("OPENAI_API_KEY")

    def config(transport):
        from agents import Agent  # type: ignore[import-untyped]

        agent = Agent(name="assistant", instructions="You are a helpful voice assistant.")
        return EasyConfig(transport=transport, agent=agent)

    run_websocket_config_server(
        config,
        allow_query_token=_allow_query_token_from_env(),
    )


if __name__ == "__main__":
    main()
