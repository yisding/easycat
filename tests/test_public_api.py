from __future__ import annotations

import ast
import importlib
import inspect
import re
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType

import pytest

import easycat

PUBLIC_IMPORT_SURFACE_ROOTS = (
    Path("README.md"),
    Path("docs"),
    Path("examples"),
    Path("src/easycat/cli/scaffold/templates"),
)

PUBLIC_API_SNAPSHOT = (
    "VoiceApp",
    "Session",
    "SessionManager",
    "SessionActions",
    "TurnTakingConfig",
    "TurnMode",
    "VADConfig",
    "SmartTurnConfig",
    "TimeoutConfig",
    "TelephonyConfig",
    "DebugConfig",
    "AudioChunk",
    "AudioFormat",
    "RunBundle",
    "EasyCatError",
    "require_env",
)

#: The packages that load the module of a name when the name is first used.
LAZY_PACKAGES = (
    "easycat",
    "easycat.agents",
    "easycat.server",
    "easycat.stt",
    "easycat.telephony",
    "easycat.testing",
    "easycat.transports",
    "easycat.tts",
)

TRANSPORT_EXTENSION_SURFACE = (
    "AudioQueueMixin",
    "ServerTransportBase",
    "TransportDegraded",
)

TESTING_EXTENSION_SURFACE = (
    "AGENT_BRIDGE_EVENT_KINDS",
    "AgentBridgeContractSuite",
    "ContractSuite",
    "JUDGE_RUBRIC",
    "ProviderContractSuite",
    "RecordSource",
    "RecordingAgentRecorder",
    "STTProviderContractSuite",
    "ScriptedAgent",
    "ScriptedSTT",
    "ScriptedTTS",
    "ScriptedTransport",
    "ScriptedTurnProviders",
    "ScriptedVAD",
    "TTSProviderContractSuite",
    "TransportContractSuite",
    "TurnResult",
    "VADProviderContractSuite",
    "assert_exact_match",
    "assert_latency",
    "assert_llm_judge",
    "assert_no_error",
    "assert_regex",
    "assert_tool_called",
    "assert_turn_completed",
    "contains_unredacted_sensitive_text",
    "extract_transcript",
    "find_record",
    "iter_records",
    "load_bundle",
    "run_scripted_audio_turn",
    "run_text_turn",
    "run_text_turns",
    "scripted_session",
    "scripted_turn_config",
    "scripted_turn_providers",
    "silent_pcm16_chunk",
    "turn_records",
)

AGENT_BRIDGE_EXTENSION_SURFACE = (
    "AgentBridgeEvent",
    "AgentRecorder",
    "AgentRunner",
    "AgentRunnerConfig",
    "AgentTurnInput",
    "BridgeTemplate",
    "AgentBridge",
    "FrameworkStateSnapshot",
    "GenericWorkflowBridge",
    "INTERRUPTION_NOTE",
    "LangChainBridge",
    "LangGraphBridge",
    "LlamaAgentsBridge",
    "OpenAIAgentsBridge",
    "PydanticAIBridge",
    "RemoteResponsesAPIBridge",
    "auto_adapt_agent",
    "clear_agent_detectors",
    "is_reusable_agent_spec",
    "journal_interruption",
    "register_agent_detector",
)

AGENT_BRIDGE_CONSTRUCTOR_SNAPSHOT = {
    "AgentRunner": "(agent: 'Any', config: 'AgentRunnerConfig | None' = None) -> 'None'",
    "BridgeTemplate": "(*, display_name: 'str | None' = None) -> 'None'",
    "GenericWorkflowBridge": ("(workflow: 'Any', *, display_name: 'str | None' = None) -> 'None'"),
    "LangChainBridge": (
        "(runnable: 'Any', *, display_name: 'str | None' = None, "
        "input_key: 'str | None' = 'input', history_key: 'str | None' = 'history', "
        "messages_input: 'bool' = False, include_types: 'Sequence[str] | None' = None, "
        "session_id: 'str | None' = None, config: 'dict[str, Any] | None' = None) -> 'None'"
    ),
    "LangGraphBridge": (
        "(graph: 'Any', *, thread_id: 'str | None' = None, "
        "messages_key: 'str | None' = 'messages', display_name: 'str | None' = None, "
        "include_types: 'Sequence[str] | None' = None) -> 'None'"
    ),
    "LlamaAgentsBridge": (
        "(workflow: 'Any | None' = None, *, client: 'Any | None' = None, "
        "base_url: 'str | None' = None, workflow_name: 'str | None' = None, "
        "input_key: 'str' = 'message', context_key: 'str | None' = 'context', "
        "turn_id_key: 'str | None' = 'turn_id', "
        "interruption_note_key: 'str | None' = 'easycat_interruption_note', "
        "preserve_context: 'bool' = True, run_kwargs: 'dict[str, Any] | None' = None, "
        "start_event_factory: "
        "'Callable[[AgentTurnInput, dict[str, Any]], Any] | None' = None, "
        "event_text_extractor: 'Callable[[Any], str | None] | None' = None, "
        "human_response_event_factory: "
        "'Callable[[AgentTurnInput], Any] | None' = None, "
        "human_response_key: 'str' = 'response', "
        "human_response_step: 'str | None' = None, "
        "display_name: 'str | None' = None, "
        "include_internal_events: 'bool' = False) -> 'None'"
    ),
    "OpenAIAgentsBridge": (
        "(agent: 'Any', *, run_config: 'Any' = None, context: 'Any' = None, "
        "use_previous_response_id: 'bool' = True, max_turns: 'int | None' = None, "
        "hooks: 'Any' = None, mcp_servers: 'list[Any] | None' = None) -> 'None'"
    ),
    "PydanticAIBridge": (
        "(*, agent: 'Any | None' = None, deps: 'Any' = None, "
        "model_settings: 'Any' = None, graph: 'Any | None' = None, "
        "state_factory: 'Callable[[], Any] | None' = None, "
        "initial_node_factory: 'Callable[[str, Any], Any] | None' = None, "
        "agents: 'list[Any] | None' = None, mcp_servers: 'list[Any] | None' = None, "
        "toolsets: 'list[Any] | None' = None) -> 'None'"
    ),
    "RemoteResponsesAPIBridge": (
        "(base_url: 'str', model: 'str', *, api_key: 'str | None' = None, "
        "timeout: 'float' = 120.0, metadata: 'dict[str, Any] | None' = None, "
        "reasoning_effort: 'str | None' = None) -> 'None'"
    ),
}


def test_public_api_snapshot() -> None:
    assert tuple(easycat.__all__) == PUBLIC_API_SNAPSHOT


def test_dir_lists_the_exports_and_nothing_else() -> None:
    assert set(dir(easycat)) == {*PUBLIC_API_SNAPSHOT, "__version__"}


def test_a_name_that_is_not_exported_is_an_attribute_error() -> None:
    with pytest.raises(AttributeError, match="module 'easycat' has no attribute 'VoiceAp'"):
        easycat.VoiceAp  # noqa: B018


@pytest.mark.parametrize("package", LAZY_PACKAGES)
def test_editors_and_the_interpreter_see_the_same_exports(package: str) -> None:
    """Editors read the imports for type checkers, and the interpreter reads the table."""
    module = importlib.import_module(package)
    imports = _type_checking_imports(module)

    assert sorted(name for _, name in imports) == dir(module)
    assert set(module.__all__) == {name for name in dir(module) if not name.startswith("_")}
    for owner, name in imports:
        assert getattr(module, name) is getattr(importlib.import_module(owner), name)


def test_public_api_contract_doc_tracks_top_level_exports() -> None:
    doc = Path("docs/public-api.md").read_text(encoding="utf-8")

    documented = _documented_top_level_allowlist(doc)
    missing = sorted(set(easycat.__all__) - documented)
    extra = sorted(documented - set(easycat.__all__))

    assert not missing, "docs/public-api.md missing exports: " + ", ".join(missing)
    assert not extra, "docs/public-api.md lists non-exported names: " + ", ".join(extra)


def test_public_api_contract_doc_has_unique_allowlist_entries() -> None:
    doc = Path("docs/public-api.md").read_text(encoding="utf-8")
    documented = _documented_top_level_allowlist_entries(doc)
    duplicates = sorted({name for name in documented if documented.count(name) > 1})

    assert not duplicates, "docs/public-api.md duplicates exports: " + ", ".join(duplicates)


def test_transport_extension_surface_is_public_and_documented() -> None:
    """`easycat.transports` exposes the out-of-tree transport building blocks.

    Provider authors subclass ``AudioQueueMixin`` / ``ServerTransportBase``
    and subscribe to ``TransportDegraded``; the extension surface must stay
    importable from ``easycat.transports`` and documented in
    ``docs/public-api.md``.
    """
    from easycat import transports

    doc = Path("docs/public-api.md").read_text(encoding="utf-8")
    try:
        section = doc.split("## Transport Extension Surface", 1)[1].split(
            "## Top-Level Allowlist", 1
        )[0]
    except IndexError as exc:
        raise AssertionError(
            "docs/public-api.md is missing the Transport Extension Surface section"
        ) from exc

    for name in TRANSPORT_EXTENSION_SURFACE:
        assert name in transports.__all__, f"easycat.transports.__all__ missing {name}"
        assert getattr(transports, name) is not None
        assert f"`{name}`" in section, f"docs/public-api.md does not document {name}"

    from easycat.events import TransportDegraded as events_transport_degraded
    from easycat.transports import TransportDegraded as transports_transport_degraded

    assert transports_transport_degraded is events_transport_degraded


def test_provider_testing_extension_surface_is_public_and_documented() -> None:
    from easycat import testing

    doc = Path("docs/public-api.md").read_text(encoding="utf-8")
    try:
        section = doc.split("## Provider Testing Extension Surface", 1)[1].split(
            "## Agent Bridge Extension Surface", 1
        )[0]
    except IndexError as exc:
        raise AssertionError(
            "docs/public-api.md is missing the Provider Testing Extension Surface section"
        ) from exc

    assert tuple(testing.__all__) == TESTING_EXTENSION_SURFACE
    for name in TESTING_EXTENSION_SURFACE:
        assert getattr(testing, name) is not None
        assert f"`{name}`" in section, f"docs/public-api.md does not document {name}"


def test_agent_bridge_extension_surface_is_public_and_documented() -> None:
    """`easycat.agents` exposes the supported bridge seam."""
    from easycat import agents

    doc = Path("docs/public-api.md").read_text(encoding="utf-8")
    try:
        section = doc.split("## Agent Bridge Extension Surface", 1)[1].split(
            "## Top-Level Allowlist", 1
        )[0]
    except IndexError as exc:
        raise AssertionError(
            "docs/public-api.md is missing the Agent Bridge Extension Surface section"
        ) from exc

    assert tuple(agents.__all__) == AGENT_BRIDGE_EXTENSION_SURFACE
    for name in AGENT_BRIDGE_EXTENSION_SURFACE:
        assert getattr(agents, name) is not None
        assert f"`{name}`" in section, f"docs/public-api.md does not document {name}"


def test_agent_bridge_constructor_signatures_are_stable() -> None:
    from easycat import agents

    actual = {
        name: str(inspect.signature(getattr(agents, name)))
        for name in AGENT_BRIDGE_CONSTRUCTOR_SNAPSHOT
    }
    assert actual == AGENT_BRIDGE_CONSTRUCTOR_SNAPSHOT


def test_servers_belong_to_the_server_package() -> None:
    """Whoever looks for a server finds its settings there, whichever protocol it speaks."""
    from easycat import server, transports

    for name in (
        "BrowserServerConfig",
        "WebSocketServerConfig",
        "WebTransportServerConfig",
        "TwilioServerConfig",
        "TelnyxServerConfig",
    ):
        assert name in server.__all__
        assert name not in transports.__all__
        assert getattr(server, name).__name__ == name


def test_factories_belong_to_the_package_of_their_part() -> None:
    from easycat.audio import create_noise_reducer
    from easycat.stt import create_stt, register_stt_provider
    from easycat.tts import create_tts, register_tts_provider
    from easycat.vad import create_vad, register_vad_provider

    for factory in (
        create_noise_reducer,
        create_stt,
        create_tts,
        create_vad,
        register_stt_provider,
        register_tts_provider,
        register_vad_provider,
    ):
        assert callable(factory)


def test_public_api_symbols_resolve() -> None:
    for name in easycat.__all__:
        assert getattr(easycat, name) is not None


def test_touching_voice_app_does_not_load_the_phone_code() -> None:
    """Cold-start guard: a bot without a phone never loads the telephony runtime.

    Runs in a fresh interpreter so the test process's own imports don't pollute
    ``sys.modules``. ``VoiceApp`` loads the modules with the telephony *settings*, for
    its own fields. The parts that act on a call have to stay lazy, and so do the
    transports with an SDK behind them.
    """
    import json
    import subprocess
    import sys

    code = (
        "import json, sys, easycat\n"
        "easycat.VoiceApp\n"
        "print(json.dumps([m for m in sys.modules if m.startswith('easycat.')]))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = set(json.loads(result.stdout))

    assert {name for name in loaded if name.startswith("easycat.telephony")} <= {
        "easycat.telephony",
        "easycat.telephony.call_identity",
        "easycat.telephony.config",
        "easycat.telephony.dtmf",
        "easycat.telephony.voicemail",
    }
    assert not loaded & {
        "easycat.server.browser",
        "easycat.transports._webrtc_audio",
        "easycat.transports.webrtc",
        "easycat.transports.webtransport",
    }


def test_culled_symbols_remain_available_from_modules() -> None:
    from easycat.agents import AgentRunner, AgentRunnerConfig
    from easycat.recipes import speak, transcribe_file
    from easycat.session import split_at_sentence_boundaries
    from easycat.session.actions import CoreSessionActionExecutor
    from easycat.testing.turns import load_bundle

    assert "AgentRunner" not in easycat.__all__
    assert "AgentRunnerConfig" not in easycat.__all__
    assert "CoreSessionActionExecutor" not in easycat.__all__
    assert "load_bundle" not in easycat.__all__
    assert "speak" not in easycat.__all__
    assert "transcribe_file" not in easycat.__all__

    assert AgentRunner.__name__ == "AgentRunner"
    assert AgentRunnerConfig.__name__ == "AgentRunnerConfig"
    assert CoreSessionActionExecutor.__name__ == "CoreSessionActionExecutor"
    assert load_bundle.__name__ == "load_bundle"
    assert speak.__name__ == "speak"
    assert transcribe_file.__name__ == "transcribe_file"
    assert split_at_sentence_boundaries("Hello world. ") == ("Hello world. ", "")


def _easycat_imports_from_ast(source: str, filename: str) -> Iterable[tuple[int, str]]:
    tree = ast.parse(source, filename=filename)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "easycat":
            for alias in node.names:
                if alias.name != "*":
                    yield node.lineno, alias.name


def _type_checking_imports(package: ModuleType) -> set[tuple[str, str]]:
    """Return each ``from module import name as name`` that only a type checker runs."""
    tree = ast.parse(Path(str(package.__file__)).read_text(encoding="utf-8"))
    block = next(
        node
        for node in tree.body
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING"
    )
    return {
        (str(statement.module), alias.name)
        for statement in block.body
        if isinstance(statement, ast.ImportFrom)
        for alias in statement.names
        if alias.asname == alias.name
    }


def _easycat_imports_from_markdown(path: Path) -> Iterable[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    for match in re.finditer(r"```(?:python|py)?\n(?P<code>.*?)```", text, flags=re.DOTALL):
        code = match.group("code")
        if "from easycat import" not in code:
            continue
        start_line = text[: match.start("code")].count("\n") + 1
        try:
            for line, name in _easycat_imports_from_ast(code, f"{path}:{start_line}"):
                yield start_line + line - 1, name
        except SyntaxError:
            for offset, line in enumerate(code.splitlines(), start=start_line):
                stripped = line.strip()
                if not stripped.startswith("from easycat import "):
                    continue
                imported = stripped.removeprefix("from easycat import ").strip("()")
                for part in imported.split(","):
                    name = part.strip().split(" as ", 1)[0]
                    if name:
                        yield offset, name


def _documented_top_level_allowlist(doc: str) -> set[str]:
    return set(_documented_top_level_allowlist_entries(doc))


def _documented_top_level_allowlist_entries(doc: str) -> list[str]:
    try:
        section = doc.split("## Top-Level Allowlist", maxsplit=1)[1]
    except IndexError as exc:
        raise AssertionError("docs/public-api.md is missing the Top-Level Allowlist") from exc

    names: list[str] = []
    for line in section.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- `") or not stripped.endswith("`"):
            continue
        names.append(stripped.removeprefix("- `").removesuffix("`"))
    return names


def test_reader_facing_surfaces_use_only_public_top_level_imports() -> None:
    public = set(easycat.__all__)
    violations: list[str] = []

    for root in PUBLIC_IMPORT_SURFACE_ROOTS:
        python_paths = [root] if root.is_file() and root.suffix == ".py" else root.rglob("*.py")
        markdown_paths = [root] if root.is_file() and root.suffix == ".md" else root.rglob("*.md")

        for path in sorted(python_paths):
            for line, name in _easycat_imports_from_ast(
                path.read_text(encoding="utf-8"), str(path)
            ):
                if name not in public:
                    violations.append(f"{path}:{line}: {name}")
        for path in sorted(markdown_paths):
            for line, name in _easycat_imports_from_markdown(path):
                if name not in public:
                    violations.append(f"{path}:{line}: {name}")

    assert not violations, "Non-public `from easycat import ...` usages:\n" + "\n".join(violations)
