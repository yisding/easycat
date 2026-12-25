from __future__ import annotations

import ast
import re
import shutil
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_UV_SYNC_EXTRA_RE = re.compile(r"--extra\s+(?P<extra>[A-Za-z0-9_.-]+)")


def _uses_default_openai_providers(path: Path) -> bool:
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(module):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            is_easy_config_call = node.func.id == "EasyConfig"
        elif isinstance(node.func, ast.Attribute):
            is_easy_config_call = (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == "EasyConfig"
                and node.func.attr in {"browser", "mic", "phone"}
            )
        else:
            is_easy_config_call = False

        if not is_easy_config_call:
            continue

        provider_overrides = {kw.arg for kw in node.keywords if kw.arg in {"stt", "tts"}}
        if provider_overrides != {"stt", "tts"}:
            return True

    return False


def _dockerfile_default_extras() -> set[str]:
    dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r'^ARG EXTRAS="(?P<extras>[^"]+)"$', dockerfile, re.MULTILINE)
    assert match is not None, "docker/Dockerfile must declare ARG EXTRAS"
    return set(_UV_SYNC_EXTRA_RE.findall(match.group("extras")))


class _DummyAgent:
    async def run(self, text: str) -> str:
        return text


def _load_slim_example(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    *,
    framework: str | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Import a slim example that starts an EasyCat app at module scope.

    Stubs both ``easycat.helpers.run`` and ``VoiceApp.run`` so importing doesn't block,
    sets any env vars the example consumes at module scope (via
    ``require_env`` or EasyConfig string shortcuts), and evicts any cached
    copy so the fresh import sees the monkeypatched ``run``.
    """
    if framework:
        pytest.importorskip(framework)

    from easycat import VoiceApp, helpers

    monkeypatch.setattr(helpers, "run", lambda config: None)
    monkeypatch.setattr(VoiceApp, "run", lambda self, *args, **kwargs: None)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    for key, value in (env or {}).items():
        monkeypatch.setenv(key, value)

    sys.modules.pop(module_name, None)
    __import__(module_name)


_REQUIRES_AGENTS = frozenset(
    {
        "examples/voice_app.py",
        "examples/voice_app_twilio.py",
        "examples/voice_app_telnyx.py",
        "examples/openai_agents_voice.py",
        "examples/ws_browser_example.py",
        "examples/webrtc_server.py",
        "examples/function_tools_openai.py",
        "examples/smart_turn_demo.py",
        "examples/combined_providers.py",
        "examples/cartesia_voice.py",
        "examples/deepgram_voice.py",
        "examples/elevenlabs_voice.py",
        "examples/output_processors.py",
        "examples/agent_event_subscription.py",
        "examples/vad_backends.py",
        "examples/noise_reduction_backends.py",
        "examples/echo_cancellation.py",
        "examples/session_actions_openai.py",
        "examples/push_to_talk.py",
        "examples/journal_ui.py",
        "examples/debug_bundle.py",
        "examples/webrtc_observability_server.py",
    }
)

_REQUIRES_PYDANTIC_AI = frozenset(
    {
        "examples/pydantic_ai_voice.py",
        "examples/function_tools_pydantic.py",
        "examples/session_actions_pydantic.py",
        "examples/pydantic_ai_workflow_voice.py",
    }
)

_REQUIRES_LANGCHAIN_OPENAI = frozenset(
    {
        "examples/langchain_voice.py",
        "examples/function_tools_langchain.py",
        "examples/session_actions_langchain.py",
        "examples/langgraph_voice.py",
        "examples/function_tools_langgraph.py",
        "examples/session_actions_langgraph.py",
    }
)

_REQUIRES_LANGGRAPH = frozenset(
    {
        "examples/langgraph_voice.py",
        "examples/function_tools_langgraph.py",
        "examples/session_actions_langgraph.py",
    }
)

_REQUIRES_LANGCHAIN = frozenset(
    {
        "examples/function_tools_langchain.py",
        "examples/session_actions_langchain.py",
    }
)


def _skip_unless_langchain_v0() -> None:
    """Skip unless ``langchain`` is importable *and* <1.0.

    The two AgentExecutor examples build their agent with
    ``langchain.agents.create_tool_calling_agent``, which LangChain 1.x
    removed (its replacement ``langchain.agents.create_agent`` returns a
    LangGraph ``CompiledStateGraph`` — covered by the langgraph
    examples).  Their import guard therefore raises ``SystemExit`` under
    1.x and the scripts exit with the install message instead of the
    expected ``OPENAI_API_KEY`` / ``STT configuration`` error.
    ``importorskip`` alone only proves ``langchain`` is importable —
    1.x is — so add an explicit major-version check.
    """
    langchain = pytest.importorskip("langchain")
    raw = getattr(langchain, "__version__", "0")
    head = "".join(c for c in str(raw).split(".")[0] if c.isdigit())
    if int(head or "0") >= 1:
        pytest.skip(
            "AgentExecutor examples require the langchain-v0 extra "
            f"(create_tool_calling_agent was removed in 1.x); found {raw}"
        )


def _python_executable() -> str:
    candidate = sys.executable or ""
    if candidate:
        return candidate
    for name in ("python3", "python"):
        resolved = shutil.which(name)
        if resolved:
            return resolved
    pytest.skip("No python executable available for subprocess test")
