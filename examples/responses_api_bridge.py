"""Use a remote agent over the OpenAI Responses API (HTTP + SSE).

``RemoteResponsesAPIBridge`` makes the session call an agent that runs on
another service speaking the ``/v1/responses`` protocol — anywhere from
``api.openai.com`` to a self-hosted gateway. It implements the full
``AgentBridge`` contract, so the session treats it like any
local bridge.

Setup: export OPENAI_API_KEY=...                       # for STT/TTS
       export EASYCAT_REMOTE_AGENT_BASE_URL=https://api.openai.com
       export EASYCAT_REMOTE_AGENT_API_KEY=...         # bearer token
       export EASYCAT_REMOTE_AGENT_MODEL=gpt-5.6-luna
       uv sync --extra quickstart --group dev
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/responses_api_bridge.py
       uv run --env-file .env python examples/responses_api_bridge.py  # if keys live in .env
"""

from easycat import require_env
from easycat.agents import RemoteResponsesAPIBridge
from easycat.config import EasyConfig
from easycat.helpers import run

require_env("OPENAI_API_KEY")
base_url = require_env("EASYCAT_REMOTE_AGENT_BASE_URL")
remote_key = require_env("EASYCAT_REMOTE_AGENT_API_KEY")
model = require_env("EASYCAT_REMOTE_AGENT_MODEL")

run(
    EasyConfig.mic(
        agent=RemoteResponsesAPIBridge(
            base_url=base_url,
            model=model,
            api_key=remote_key,
            reasoning_effort="none",
        ),
    )
)
