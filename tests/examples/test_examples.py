"""Every example loads, and its bot can run after the Setup commands at its top.

``test_fastapi_phone_examples.py`` tests the two examples with a web server of their own.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import re
import runpy
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from packaging.requirements import Requirement

from easycat import Session, VoiceApp
from easycat.app import AppCheck
from easycat.events import BotStoppedSpeaking
from easycat.testing import assert_tool_called, run_text_turn, scripted_session
from easycat.testing.scripted import ScriptedSTT, scripted_turn_providers

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> list[AppCheck]:
    """Look at the bot that an example runs, instead of running it."""
    found: list[AppCheck] = []

    def check_instead(app: VoiceApp, where: Any = "local", **options: Any) -> None:
        found.append(app.check(where, **options))

    monkeypatch.setattr(VoiceApp, "run", check_instead)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return found


def _packages(extras: set[str]) -> set[str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = pyproject["project"]["optional-dependencies"]
    return {Requirement(line).name for extra in extras for line in requirements[extra]}


@pytest.mark.parametrize(
    ("example", "where", "sdks"),
    [
        ("voice_app.py", "browser", ["agents"]),
        ("ws_server.py", "websocket", ["agents"]),
        ("webrtc_server.py", "browser", ["agents"]),
        ("webtransport_server.py", "webtransport", ["agents"]),
        ("custom_stt_provider.py", "local", ["agents"]),
        ("langchain_voice.py", "local", ["langchain_openai"]),
        ("langgraph_voice.py", "local", ["langchain_openai", "langgraph"]),
    ],
)
def test_the_bot_of_an_example_can_run(
    example: str,
    where: str,
    sdks: list[str],
    checks: list[AppCheck],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for sdk in sdks:
        pytest.importorskip(sdk)
    # The files that the openssl command of the WebTransport example makes.
    monkeypatch.chdir(tmp_path)
    for name in ("cert.pem", "key.pem"):
        (tmp_path / name).touch()

    runpy.run_path(str(ROOT / "examples" / example), run_name="__main__")

    (check,) = checks
    assert check.where == where
    assert [each for each in check.problems if each.kind != "missing-extra"] == []

    # What this machine lacks has to be in the setup command.
    setup = ast.get_docstring(ast.parse((ROOT / "examples" / example).read_text(encoding="utf-8")))
    assert setup is not None
    installed = _packages(set(re.findall(r"--extra ([\w-]+)", setup)))
    missing = {
        each.error.context["extra"]
        for each in (*check.problems, *check.warnings)
        if each.kind == "missing-extra"
    }
    assert _packages(missing) <= installed


def _load(example: str, *sdks: str) -> ModuleType:
    for sdk in sdks:
        pytest.importorskip(sdk)
    return importlib.reload(importlib.import_module(f"examples.{example}"))


async def _have_a_conversation(session: Session) -> None:
    answered = asyncio.Event()
    session.event_bus.subscribe(BotStoppedSpeaking, lambda _event: answered.set())
    async with session, asyncio.timeout(10):
        await answered.wait()


def test_journal_demo_prints_the_conversation(capsys: pytest.CaptureFixture[str]) -> None:
    runpy.run_path(str(ROOT / "examples" / "journal_demo.py"), run_name="__main__")

    printed = capsys.readouterr().out
    assert "stt_final" in printed
    assert "agent_final" in printed


async def test_custom_stt_provider_prints_what_it_hears(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    example = _load("custom_stt_provider", "agents")
    monkeypatch.setattr(example, "create_stt", lambda _name: ScriptedSTT("hello"))

    await _have_a_conversation(scripted_session(stt=example.PrintingSTT))

    assert "[final] hello" in capsys.readouterr().out


def test_custom_transport_keeps_what_the_local_transport_can_do() -> None:
    from easycat.transports import LocalTransport

    example = _load("custom_transport", "agents")
    inner = LocalTransport()
    wrapped = example.CountingTransport(inner)

    for attribute in (
        "transport_kind",
        "send_audio_is_nonblocking",
        "reports_audio_delivery",
        "drain_aec_reference_frames",
        "pending_playout_ms",
        "set_event_bus",
        "set_session_id",
        "set_runtime_scope",
    ):
        assert getattr(wrapped, attribute) == getattr(inner, attribute)


async def test_custom_transport_counts_the_audio() -> None:
    example = _load("custom_transport", "agents")
    transport = example.CountingTransport(scripted_turn_providers().transport)

    await _have_a_conversation(scripted_session(transport=transport))

    assert transport.bytes_in > 0
    assert transport.bytes_out > 0


async def test_langgraph_voice_uses_its_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    langchain_openai = pytest.importorskip("langchain_openai")
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools: Any, **_options: Any) -> Any:
            return self

    monkeypatch.setattr(
        langchain_openai,
        "ChatOpenAI",
        lambda **_options: Model(
            responses=[
                AIMessage("", tool_calls=[{"name": "end_call", "args": {}, "id": "1"}]),
                AIMessage("Goodbye!"),
            ]
        ),
    )
    example = _load("langgraph_voice", "langgraph")

    result = await run_text_turn(example.app, "That is all, bye.")

    assert_tool_called(result, tool_name="end_call")
    assert result.response == "Goodbye!"
