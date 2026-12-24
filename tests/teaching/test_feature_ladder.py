from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import runpy
import sys
from pathlib import Path

import pytest

from easycat import EasyConfig, RunBundle
from easycat.cli.docs import _docs_entries
from easycat.stt import OpenAIRealtimeSTTConfig
from tests.teaching import _script_runner as script_runner

REPO_ROOT = Path(__file__).resolve().parents[2]
FEATURE_LADDER = REPO_ROOT / "docs" / "using-easycat"
# The ladder table has no Status column: every rung is published, so the column
# only ever read "Available" (gh 1071). The row shape is still pinned so the
# table cannot drift from the chapter folders.
CHAPTER_ROW_RE = re.compile(
    r"^\| (?P<number>\d+) "
    r"\| \[`(?P<name>[^`]+)`\]\(\./(?P<link>[^)]+)/\) "
    r"\| (?P<features>[^|]+) \|$",
    flags=re.MULTILINE,
)
API_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9_]*_API_KEY\b")
UV_EXTRA_RE = re.compile(r"--extra\s+(?P<extra>[A-Za-z0-9_.-]+)")


def _chapter_dirs() -> list[Path]:
    return sorted(FEATURE_LADDER.glob("[0-9][0-9]-*"))


def _prerequisites(readme: str) -> str:
    return readme.split("## Prerequisites", 1)[1].split("\n## ", 1)[0]


def _prose(readme: str) -> str:
    """Join wrapped lines, so a phrase is found wherever the paragraph breaks."""
    return " ".join(readme.split())


def _run_offline(script: Path, *args: str) -> str:
    completed = script_runner.run(
        [sys.executable, str(script), *args],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env={key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")},
    )
    return completed.stdout


def _required_env_vars(tree: ast.AST) -> set[str]:
    required: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "require_env":
            continue
        first_arg = node.args[0]
        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
            required.add(first_arg.value)
    return required


def test_feature_ladder_rows_match_published_chapters() -> None:
    readme = (FEATURE_LADDER / "README.md").read_text(encoding="utf-8")
    rows = [match.groupdict() for match in CHAPTER_ROW_RE.finditer(readme)]
    chapter_dirs = [path.name for path in _chapter_dirs()]

    assert [row["link"] for row in rows] == chapter_dirs
    assert [row["name"] for row in rows] == chapter_dirs
    assert [int(row["number"]) for row in rows] == list(range(len(chapter_dirs)))


def test_feature_chapters_have_self_contained_reader_entrypoints() -> None:
    missing: list[str] = []

    for chapter in _chapter_dirs():
        for filename in ("README.md", "EXERCISES.md", "main.py"):
            if not (chapter / filename).exists():
                missing.append(f"{chapter.name}/{filename}")
        if not (chapter / "README.md").exists():
            continue
        readme = (chapter / "README.md").read_text(encoding="utf-8")
        exercises = (chapter / "EXERCISES.md").read_text(encoding="utf-8")
        chapter_docs = f"{readme}\n{exercises}"
        for script in chapter.glob("*.py"):
            command = f"uv run python docs/using-easycat/{chapter.name}/{script.name}"
            if command not in chapter_docs:
                missing.append(f"{chapter.name}: documented `{command}`")

    assert not missing, "Feature chapters missing reader entrypoints: " + ", ".join(missing)


@pytest.mark.parametrize("ladder", ["teaching", "using-easycat"])
def test_folded_answers_are_rendered_on_the_docs_site(ladder: str) -> None:
    """MkDocs shows the Markdown in a plain ``<details>`` as raw text."""
    raw = [
        f"{page.relative_to(REPO_ROOT)}:{number}"
        for page in sorted((REPO_ROOT / "docs" / ladder).rglob("*.md"))
        for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), 1)
        if "<details" in line and not line.startswith('<details markdown="1">')
    ]

    assert raw == [], 'start the line with <details markdown="1">, outside any list'


def test_feature_chapter_prerequisites_cover_script_requirements() -> None:
    stale: list[str] = []

    for chapter in _chapter_dirs():
        readme = (chapter / "README.md").read_text(encoding="utf-8")
        prerequisites = _prerequisites(readme)
        script_keys: set[str] = set()
        script_env_vars: set[str] = set()
        script_extras: set[str] = set()
        for script in chapter.glob("*.py"):
            source = script.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=script.as_posix())
            docstring = ast.get_docstring(tree) or ""
            script_keys.update(API_KEY_RE.findall(docstring))
            script_env_vars.update(_required_env_vars(tree))
            script_extras.update(UV_EXTRA_RE.findall(docstring))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    script_keys.update(API_KEY_RE.findall(node.value))

        missing_keys = sorted(script_keys - set(API_KEY_RE.findall(prerequisites)))
        missing_env_vars = sorted(
            script_env_vars - set(re.findall(r"\b[A-Z][A-Z0-9_]+\b", prerequisites))
        )
        missing_extras = sorted(script_extras - set(UV_EXTRA_RE.findall(prerequisites)))
        if missing_keys or missing_env_vars or missing_extras:
            stale.append(
                f"{chapter.name}: missing keys {missing_keys or '-'}, "
                f"env vars {missing_env_vars or '-'}, "
                f"extras {missing_extras or '-'}"
            )
        if script_env_vars and "uv run easycat doctor --env-file .env" not in prerequisites:
            stale.append(f"{chapter.name}: missing .env doctor preflight")
        if script_env_vars and "add `--env-file .env` after `uv run`" not in prerequisites:
            stale.append(f"{chapter.name}: missing .env runtime guidance")

    assert not stale, "Feature chapter prerequisites drifted:\n" + "\n".join(stale)


def test_first_feature_chapter_uses_only_the_public_easycat_app_surface() -> None:
    script = FEATURE_LADDER / "00-first-voice-app" / "main.py"
    tree = ast.parse(script.read_text(encoding="utf-8"), filename=script.as_posix())
    easycat_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("easycat")
    ]

    assert len(easycat_imports) == 1
    assert easycat_imports[0].module == "easycat"
    assert {alias.name for alias in easycat_imports[0].names} == {"VoiceApp", "require_env"}
    assert 'app.run("local")' in script.read_text(encoding="utf-8")


def test_first_feature_chapter_names_the_registered_realtime_stt() -> None:
    exercises = (FEATURE_LADDER / "00-first-voice-app" / "EXERCISES.md").read_text(
        encoding="utf-8"
    )

    assert 'stt="openai-realtime"' in exercises
    assert 'stt="openai/realtime"' not in exercises
    default_config = EasyConfig(openai_api_key="test-key")
    explicit_config = EasyConfig(openai_api_key="test-key", stt="openai-realtime")
    assert isinstance(default_config.stt, OpenAIRealtimeSTTConfig)
    assert explicit_config.stt == default_config.stt


def test_runtime_modes_chapter_covers_every_voice_app_mode_and_boundary() -> None:
    chapter = FEATURE_LADDER / "01-runtime-modes"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for mode in ("local", "browser", "websocket", "twilio"):
        assert f'"{mode}"' in script
        assert f"main.py {mode}" in readme
    for extra in ("quickstart", "webrtc", "telephony"):
        assert f"--extra {extra}" in _prerequisites(readme)
    for env_var in ("OPENAI_API_KEY", "TWILIO_STREAM_URL", "TWILIO_AUTH_TOKEN"):
        assert env_var in _prerequisites(readme)
    for concept in (
        "fresh session per connection",
        "config_factory",
        "`run()` versus `serve()`",
        "non-loopback browser or WebSocket bind without authentication",
    ):
        assert concept in _prose(readme)


def test_runtime_modes_inspect_shows_what_each_mode_changes_without_credentials() -> None:
    pytest.importorskip("agents")
    chapter = FEATURE_LADDER / "01-runtime-modes"
    printed = _run_offline(chapter / "main.py", "inspect")

    rows = {line.split()[0]: line.split()[1:] for line in printed.splitlines()[1:]}
    # speech rate, unit, EasyCat echo cancellation, smart turn
    assert rows["local"] == ["24", "kHz", "on", "on"]
    assert rows["browser"] == ["16", "kHz", "on", "off"]
    assert rows["websocket"] == ["16", "kHz", "off", "off"]
    assert rows["twilio"] == ["8", "kHz", "off", "off"]
    assert rows["telnyx"] == ["16", "kHz", "off", "off"]
    assert printed.strip() in (chapter / "README.md").read_text(encoding="utf-8")


def test_provider_chapter_teaches_shortcuts_typed_voices_and_discovery() -> None:
    chapter = FEATURE_LADDER / "02-providers-and-voices"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for profile in ("list", "openai", "deepgram-stt", "elevenlabs-voice"):
        assert f'"{profile}"' in script
        assert f"main.py {profile}" in readme
    for public_name in ("available_stt_providers", "available_tts_providers"):
        assert public_name in script
        assert public_name in readme
    for provider_surface in (
        'stt="deepgram/nova-2"',
        "OpenAITTSConfig",
        "ElevenLabsTTSConfig",
        "voice=",
        "voice_id=",
    ):
        assert provider_surface in script
    for concept in (
        "STT and TTS have separate registries",
        "Typed configs take precedence",
        "Specs are reusable; live providers are not",
        "Audio alignment stays automatic",
    ):
        assert concept in _prose(readme)


@pytest.mark.parametrize(
    "stt",
    ["openai-realtime", "openai", "deepgram/nova-2", "deepgram/flux", "elevenlabs", "cartesia"],
)
def test_provider_chapter_says_who_ends_the_turn(stt: str, monkeypatch) -> None:
    for name in ("OPENAI", "DEEPGRAM", "ELEVENLABS", "CARTESIA"):
        monkeypatch.setenv(f"{name}_API_KEY", "test-key")
    readme = (FEATURE_LADDER / "02-providers-and-voices" / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith(f"| `{stt}`"))

    # The local preset turns smart turn off exactly when the STT ends turns itself.
    provider_ends_turns = not EasyConfig.mic(agent=None, stt=stt).smart_turn.enabled
    assert ("**the provider**" in row) is provider_ends_turns


def test_provider_chapter_lists_builtin_providers_without_credentials() -> None:
    script = FEATURE_LADDER / "02-providers-and-voices" / "main.py"
    completed = script_runner.run(
        [sys.executable, str(script), "list"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env={key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")},
    )

    assert "STT providers:" in completed.stdout
    assert "openai-realtime" in completed.stdout
    assert "deepgram" in completed.stdout
    assert "TTS providers:" in completed.stdout
    assert "elevenlabs" in completed.stdout


def test_conversation_controls_chapter_builds_distinct_policy_profiles() -> None:
    chapter = FEATURE_LADDER / "03-conversation-controls"
    script = chapter / "main.py"
    namespace = runpy.run_path(str(script))
    profile_config = namespace["profile_config"]

    balanced_audio, balanced_turns = profile_config("balanced")
    assert balanced_audio == {}
    assert balanced_turns.end_of_turn_silence_ms == 500

    vad_audio, vad_turns = profile_config("vad-only")
    assert vad_audio["smart_turn"] is False
    assert vad_audio["enable_echo_cancellation"] is True
    assert vad_turns.end_of_turn_silence_ms == 700

    fast_audio, fast_turns = profile_config("fast")
    assert fast_audio["smart_turn"] is True
    assert fast_audio["smart_turn_sensitivity"] == 0.7
    assert fast_turns.end_of_turn_silence_ms == 400

    clean_audio, _ = profile_config("clean")
    assert clean_audio["enable_noise_reduction"] is True
    assert clean_audio["enable_echo_cancellation"] is True

    raw_audio, _ = profile_config("raw")
    assert raw_audio["smart_turn"] is False
    assert raw_audio["enable_noise_reduction"] is False
    assert raw_audio["enable_echo_cancellation"] is False


def test_conversation_controls_teaches_barge_in_and_push_to_talk_boundaries() -> None:
    chapter = FEATURE_LADDER / "03-conversation-controls"
    readme = (chapter / "README.md").read_text(encoding="utf-8")
    main_script = (chapter / "main.py").read_text(encoding="utf-8")
    ptt_script = (chapter / "push_to_talk.py").read_text(encoding="utf-8")

    for profile in ("balanced", "vad-only", "fast", "clean", "raw"):
        assert f'"{profile}"' in main_script
        assert f"main.py {profile}" in readme
    for surface in (
        "smart_turn",
        "enable_noise_reduction",
        "TurnManagerConfig",
        "EasyConfig.mic",
        "VoiceApp(config=config)",
    ):
        assert surface in main_script
    for surface in (
        "TurnMode.PUSH_TO_TALK",
        "create_session",
        "run_stdin_push_to_talk_session",
    ):
        assert surface in ptt_script
    for concept in (
        "VAD answers",
        "Interruption cancels work",
        "application calls `session.start_turn()` and `session.end_turn()`",
        "Echo cancellation (AEC)",
        "Noise reduction (NR)",
    ):
        assert concept in _prose(readme)


def test_conversation_controls_timeline_compares_the_waits_without_credentials() -> None:
    chapter = FEATURE_LADDER / "03-conversation-controls"
    printed = _run_offline(chapter / "main.py", "timeline")
    waits: dict[str, list[int]] = {}
    for line in printed.splitlines():
        name, *cells = line.split()[:5] or [""]
        if len(cells) == 4 and all(cell.isdigit() for cell in cells):
            waits[name] = [int(cell) for cell in cells]
    assert list(waits) == ["balanced", "vad-only", "fast", "clean", "raw"]

    # Columns: finished, unsure, unfinished, unfinished with a full stop. Only lower
    # bounds and orderings, because a busy machine can make any of these waits longer.
    finished, unsure, unfinished, punctuated = zip(
        *(waits[name] for name in ("balanced", "fast")), strict=True
    )
    assert max(finished) < 400, "a confident smart turn should not wait for the clock"
    assert unsure[0] >= 500, "balanced should wait when the model is unsure"
    assert unsure[1] < 400, "fast should accept the same unsure score"
    assert unfinished[0] >= 500
    assert unfinished[1] >= 400
    assert punctuated[0] >= 500, "punctuation should not shorten the wait after smart turn"
    assert waits["vad-only"][0] >= 700
    assert 250 <= waits["vad-only"][3] < waits["vad-only"][2]


def test_tools_actions_chapter_keeps_tools_effects_events_and_speech_separate() -> None:
    chapter = FEATURE_LADDER / "04-tools-actions"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        "function_tool",
        "SessionActions",
        "context=actions",
        "session_actions=actions",
        "default_pronunciation_processors",
        "PauseProcessor",
        'style="ellipsis"',
        "session.on(",
        "run_session",
    ):
        assert surface in script
    for concept in (
        "A normal tool returns information",
        "A session action requests a controlled side effect",
        "Tool events observe; they do not act",
        "Output processors change speech, not meaning",
        "does not synthesize filler speech automatically",
    ):
        assert concept in _prose(readme)


def test_tools_actions_pronunciation_preview_runs_without_credentials() -> None:
    chapter = FEATURE_LADDER / "04-tools-actions"
    printed = _run_offline(chapter / "main.py", "preview")
    agent_text, spoken_text, careless = printed.splitlines()

    assert agent_text.startswith("Agent text: Siobhan Nguyen's phone number")
    assert spoken_text.startswith("Spoken text: shi-vawn win's phone number")
    assert "1 ... 5 ... 5 ... 5" in spoken_text
    # The built-in rules leave a date alone; the home-made one does not.
    assert spoken_text.endswith("Updated 2026-12-24.")
    assert careless == "Careless rule: Updated 2 ... 0 ... 2 ... 6 ... 1 ... 2 ... 2 ... 4."
    assert printed.strip() in (chapter / "README.md").read_text(encoding="utf-8")


def test_agent_bridges_chapter_maps_supported_frameworks_and_custom_boundaries() -> None:
    chapter = FEATURE_LADDER / "05-agent-bridges"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for adapter in (
        "OpenAIAgentsBridge",
        "PydanticAIBridge",
        "LangChainBridge",
        "LangGraphBridge",
        "LlamaAgentsBridge",
        "RemoteResponsesAPIBridge",
        "GenericWorkflowBridge",
        "AgentRunner",
    ):
        assert adapter in script
        assert adapter in readme
    for surface in ("auto_adapt_agent", "EasyConfig.mic", "VoiceApp"):
        assert surface in script
    for concept in (
        "Auto-detection is the default path",
        "Construct a bridge when you need bridge options",
        "Custom workflows have shallow and deep modes",
        "fresh one inside `config_factory` for each connection",
        "subclass public `BridgeTemplate`",
    ):
        assert concept in _prose(readme)


def test_agent_bridges_matrix_runs_without_framework_sdks_or_credentials() -> None:
    script = FEATURE_LADDER / "05-agent-bridges" / "main.py"
    completed = script_runner.run(
        [sys.executable, str(script), "matrix"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env={key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")},
    )

    assert "agents.Agent -> OpenAIAgentsBridge" in completed.stdout
    assert "compiled LangGraph -> LangGraphBridge" in completed.stdout
    assert "SupportWorkflow -> GenericWorkflowBridge (deep_mode=False)" in completed.stdout
    assert "PlainAgent -> unchanged; Session adds AgentRunner" in completed.stdout


def test_agent_bridges_latency_shows_streaming_speaks_first_without_credentials() -> None:
    printed = _run_offline(FEATURE_LADDER / "05-agent-bridges" / "main.py", "latency")
    waits = {
        line.rsplit(maxsplit=2)[0].strip(): tuple(int(cell) for cell in line.split()[-2:])
        for line in printed.splitlines()
        if line.startswith(("returns", "yields"))
    }

    whole_first_audio, whole_complete = waits["returns a string"]
    streamed_first_audio, streamed_complete = waits["yields words"]
    assert whole_first_audio >= whole_complete - 50, "a whole answer cannot be spoken early"
    assert streamed_first_audio < streamed_complete - 500
    assert streamed_first_audio < whole_first_audio - 500


def test_session_control_chapter_uses_public_lifecycle_and_event_surfaces() -> None:
    chapter = FEATURE_LADDER / "06-session-control"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        "EasyConfig.mic",
        "create_session",
        "create_text_session",
        "session.on(",
        "session.subscribe_event(",
        "session.send_text(",
        "session.reset_state()",
        "session.wait_closed()",
        "run_session",
    ):
        assert surface in script
    for concept in (
        "Use one public teardown verb",
        "Choose the event subscription surface",
        "Text turns use the real agent path",
        "Reset a conversation without replacing the session",
        "Stopped does not mean uninspectable",
        "`stop(force=True)`",
    ):
        assert concept in _prose(readme)


def test_session_control_text_lifecycle_runs_without_credentials() -> None:
    script = FEATURE_LADDER / "06-session-control" / "main.py"
    completed = script_runner.run(
        [sys.executable, str(script), "text"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env={key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")},
    )

    assert "Reply 1: Workflow turn 1: first message" in completed.stdout
    assert "Reply 2: Workflow turn 2: second message" in completed.stdout
    assert "Reply after reset: Workflow turn 1: after reset" in completed.stdout
    assert "Post-stop guard: Session has been stopped" in completed.stdout


def test_session_control_shows_that_only_a_forced_stop_cuts_a_reply() -> None:
    printed = _run_offline(FEATURE_LADDER / "06-session-control" / "main.py", "turn")
    played = {
        match["way"]: (int(match["played"]), int(match["total"]))
        for match in re.finditer(
            r"^(?P<way>\S+)\s+played\s+(?P<played>\d+) of (?P<total>\d+) frames",
            printed,
            flags=re.MULTILINE,
        )
    }

    assert played["stop()"] == (50, 50)
    assert played["stop(force=True)"][0] < 40
    assert played["end_call()"] == (50, 50)
    order = ["TurnStarted", "TurnEnded", "STTFinal", "AgentRequestStarted", "AudioOut"]
    assert sorted(order, key=printed.index) == order
    # The text is complete long before the caller has heard the last frame.
    end = [printed.index(name) for name in ("AgentFinal", "frame 50 of 50", "BotStoppedSpeaking")]
    assert sorted(end) == end


def test_observability_chapter_records_and_explains_postmortem_surfaces() -> None:
    chapter = FEATURE_LADDER / "07-observability"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        'debug="full"',
        "session.journal.read()",
        "session.export_debug_bundle(",
        '"baseline.bundle"',
        '"candidate.bundle"',
    ):
        assert surface in script
    for command in (
        "easycat bundles show",
        "easycat inspect",
        "easycat replay",
        "easycat diff",
        "easycat debugger serve",
        "easycat journal grep",
        "easycat bundles export",
    ):
        assert command in readme
    for concept in (
        "Journal and bundle are different forms",
        "Replay safely",
        "Output redaction is not bundle redaction",
        '`debug="full"` does not open a browser',
        "Tool policy selects `deny`, `stub`, or `allow`",
    ):
        assert concept in _prose(readme)


def test_observability_pair_supports_show_replay_and_diff_without_credentials(
    tmp_path: Path,
) -> None:
    script = FEATURE_LADDER / "07-observability" / "main.py"
    bundles = tmp_path / "bundles"
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    env["EASYCAT_DATA_DIR"] = str(tmp_path / "data")
    script_runner.run(
        [sys.executable, str(script), "pair", str(bundles)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    baseline = bundles / "baseline.bundle"
    candidate = bundles / "candidate.bundle"
    easycat = Path(sys.executable).with_name("easycat")
    show = script_runner.run(
        [str(easycat), "bundles", "show", str(baseline), "--json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    replay = script_runner.run(
        [
            str(easycat),
            "replay",
            str(baseline),
            "--fidelity",
            "artifact",
            "--tool-policy",
            "deny",
            "--json",
        ],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    diff = script_runner.run(
        [str(easycat), "diff", str(baseline), str(candidate), "--json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )

    show_payload = json.loads(show.stdout)
    replay_payload = json.loads(replay.stdout)
    diff_payload = json.loads(diff.stdout)
    assert show_payload["status"] == "ok"
    assert show_payload["turn_count"] == 2
    assert replay_payload["fidelity_effective"] == "artifact"
    assert replay_payload["side_effecting"] is False
    assert len(diff_payload["turns"]) == 2
    assert all(turn["transcript"]["changed"] for turn in diff_payload["turns"])


def test_observability_incidents_record_what_each_caller_met_without_credentials(
    tmp_path: Path, monkeypatch
) -> None:
    # The scripted calls run with debug="full", which writes journals to disk.
    monkeypatch.setenv("EASYCAT_DATA_DIR", str(tmp_path / "data"))
    script = FEATURE_LADDER / "07-observability" / "main.py"
    _run_offline(script, "incidents", str(tmp_path))

    first_token_ms = {}
    for name in ("good", "slow"):
        at_ns: dict[str, int] = {}
        for record in RunBundle.load(tmp_path / f"{name}.bundle").records():
            at_ns.setdefault(record["name"], record["timing"]["mono_ns"])
        waited_ns = at_ns["agent_delta"] - at_ns["agent_request_started"]
        first_token_ms[name] = waited_ns / 1_000_000
    assert first_token_ms["slow"] - first_token_ms["good"] > 1_500

    # The caller heard nothing in one call, and was misheard in the other.
    assert "bot " not in _run_offline(script, "read", str(tmp_path / "silent.bundle"))
    misheard = _run_offline(script, "read", str(tmp_path / "wrong.bundle"))
    assert "caller  what are your opening offers" in misheard


def test_testing_evals_chapter_uses_real_offline_turn_and_assertion_surfaces() -> None:
    chapter = FEATURE_LADDER / "08-testing-evals"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        "EvalCase",
        "run_text_turn",
        "assert_exact_match",
        "assert_regex",
        "assert_turn_completed",
        "assert_no_error",
        "assert_llm_judge",
        "assert_latency",
        'percentile="p95"',
    ):
        assert surface in script
    for concept in (
        "The testing ladder",
        "Assertions work on turns and bundles",
        "Eval cases separate input from oracle",
        "Judges are one oracle, not ground truth",
        "Report latency or gate latency deliberately",
        "There is no separate `easycat eval` CLI command",
        "smoke --json` is a low-sample live integration",
        "sweep --require-samples --json` collects",
    ):
        assert concept in _prose(readme)


def test_testing_evals_suite_passes_and_latency_budget_can_fail_without_credentials() -> None:
    script = FEATURE_LADDER / "08-testing-evals" / "main.py"
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    passing = script_runner.run(
        [sys.executable, str(script)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    failing = script_runner.run(
        [sys.executable, str(script), "--max-ms", "0"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )

    assert "PASS hours:" in passing.stdout
    assert "PASS refund:" in passing.stdout
    assert "PASS misheard:" in passing.stdout
    assert "PASS voice turn: first sound" in passing.stdout
    assert "PASS latency: p95 <= 5000.0 ms across 3 turns" in passing.stdout
    assert failing.returncode != 0
    assert "exceeds budget 0.0 ms" in failing.stderr


def test_multi_caller_chapter_uses_public_server_auth_capacity_and_lifecycle_surfaces() -> None:
    chapter = FEATURE_LADDER / "09-multi-caller"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        "BearerTokenAuth",
        "CapacityGate",
        "enforce_bind_guard",
        'authorization_header=f"Bearer {TOKEN}"',
        "LocalSupervisor(max_sessions=1",
        '== ("capacity", None, 1)',
        "gate.start_draining()",
        "gate.drain(",
    ):
        assert surface in script
    for concept in (
        "One connection, one fresh session",
        "Authentication happens before allocation",
        "Non-loopback binds fail closed",
        "Capacity rejects instead of queueing callers",
        "The helper owns connection teardown",
        "Use `VoiceServer` for one production process policy",
        "Graceful shutdown is admission control plus a deadline",
    ):
        assert concept in _prose(readme)


def test_multi_caller_checkpoint_proves_isolation_and_bounded_rejection() -> None:
    script = FEATURE_LADDER / "09-multi-caller" / "main.py"
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    result = script_runner.run(
        [sys.executable, str(script)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )

    assert "PASS auth: missing bearer token rejected before session creation" in result.stdout
    assert "PASS capacity: extra caller rejected instead of queued" in result.stdout
    assert "PASS isolation: released slot created fresh session 2" in result.stdout
    assert "PASS shutdown: draining rejected new work and stopped session 2" in result.stdout
    assert "PASS bind guard: public unauthenticated endpoint failed closed" in result.stdout


@pytest.mark.integration_socket
def test_multi_caller_server_isolates_callers_but_shares_one_event_loop() -> None:
    chapter = FEATURE_LADDER / "09-multi-caller"
    printed = _run_offline(chapter / "three_callers.py")
    slots, silences = printed.split("Longest silence inside caller B's reply\n")

    # No timing in the first half, so the chapter must show exactly this.
    shown = (chapter / "README.md").read_text(encoding="utf-8")
    assert "\n".join(line.rstrip() for line in slots.strip().splitlines()) in shown
    assert "no token  refused: HTTP 401" in slots
    assert "caller C  refused: 1013" in slots
    assert "later     This is conversation 3." in slots

    _, awaiting, blocking = (int(line.split()[-2]) for line in silences.splitlines())
    assert blocking >= 900, "a blocking lookup should stop the other caller's audio"
    assert awaiting < blocking - 400


@pytest.mark.parametrize("failure_type", [RuntimeError, asyncio.CancelledError])
async def test_multi_caller_start_failure_releases_capacity(failure_type) -> None:
    script = FEATURE_LADDER / "09-multi-caller" / "main.py"
    namespace = runpy.run_path(str(script))
    demo_session = namespace["DemoSession"]

    class FailingSession(demo_session):
        async def start(self) -> None:
            raise failure_type("startup failed")

    supervisor_type = namespace["LocalSupervisor"]
    module_globals = supervisor_type.connect.__globals__
    module_globals["DemoSession"] = FailingSession
    supervisor = supervisor_type(max_sessions=1, events=[])
    authorized = namespace["Request"](authorization_header=f"Bearer {namespace['TOKEN']}")

    with pytest.raises(failure_type, match="startup failed"):
        await supervisor.connect("failed", authorized)

    assert supervisor.sessions == {}
    assert supervisor.gate.active_count == 0
    assert supervisor.gate.reserved_count == 0

    module_globals["DemoSession"] = demo_session
    outcome, replacement = await supervisor.connect("replacement", authorized)
    assert outcome == "accepted"
    assert replacement is not None


@pytest.mark.parametrize("failure_type", [RuntimeError, asyncio.CancelledError])
async def test_multi_caller_stop_failure_releases_capacity(failure_type) -> None:
    script = FEATURE_LADDER / "09-multi-caller" / "main.py"
    namespace = runpy.run_path(str(script))
    demo_session = namespace["DemoSession"]

    class FailingStopSession(demo_session):
        async def stop(self, *, force: bool = False) -> None:
            raise failure_type("shutdown failed")

    supervisor_type = namespace["LocalSupervisor"]
    module_globals = supervisor_type.connect.__globals__
    module_globals["DemoSession"] = FailingStopSession
    supervisor = supervisor_type(max_sessions=1, events=[])
    authorized = namespace["Request"](authorization_header=f"Bearer {namespace['TOKEN']}")

    outcome, session = await supervisor.connect("failed", authorized)
    assert outcome == "accepted"
    assert session is not None
    with pytest.raises(failure_type, match="shutdown failed"):
        await supervisor.disconnect("failed")

    assert supervisor.sessions == {}
    assert supervisor.gate.active_count == 0
    assert supervisor.gate.reserved_count == 0

    module_globals["DemoSession"] = demo_session
    outcome, replacement = await supervisor.connect("replacement", authorized)
    assert outcome == "accepted"
    assert replacement is not None


def test_telephony_chapter_uses_public_twilio_trust_callback_and_action_surfaces() -> None:
    chapter = FEATURE_LADDER / "10-telephony"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        "compute_twilio_webhook_signature",
        "validate_twilio_webhook_signature",
        "TwilioStreamTokenStore",
        "twiml_connect_stream",
        "parse_gather_webhook",
        "parse_call_status_callback",
        "match_screening_platform",
        "classify_ivr_prompt",
        "TwilioSessionActionExecutor",
        "SendDTMFAction",
        "TransferCallAction",
        "EndCallAction",
    ):
        assert surface in script
    for concept in (
        "A Twilio call crosses two planes",
        "Validate the public URL Twilio signed",
        "Preserve call identity across callbacks and media",
        "Inbound media is one session per call",
        "Status callbacks drive call lifecycle",
        "DTMF has input and output paths",
        "Screening, voicemail, and IVR are different states",
        "Call control stays provider-neutral at the session boundary",
        "Outbound calling is a policy boundary",
        "Interruptions must clear provider playback",
    ):
        assert concept in _prose(readme)


def test_telephony_checkpoint_runs_without_credentials_or_twilio_sdk() -> None:
    script = FEATURE_LADDER / "10-telephony" / "main.py"
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    result = script_runner.run(
        [sys.executable, str(script)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )

    assert "PASS handoff: signed webhook minted one-use media authorization" in result.stdout
    assert "PASS callbacks: DTMF, status, screening, and IVR inputs classified" in result.stdout
    assert "PASS actions: DTMF, transfer, and hangup mapped to Twilio updates" in result.stdout


@pytest.mark.integration_socket
def test_telephony_call_shows_what_is_left_in_the_carrier_buffer() -> None:
    printed = _run_offline(FEATURE_LADDER / "10-telephony" / "one_call.py")
    frame, interrupted, goodbye = printed.strip().split("\n\n")
    assert "160 bytes" in frame and "640 bytes" in frame

    def seconds(block: str) -> list[list[float]]:
        return [
            [float(value) for value in re.findall(r"(\d+\.\d) s\b", line)]
            for line in block.splitlines()[1:]
        ]

    # Speech over audio that only the carrier still holds is an interruption too.
    assert interrupted.count("clear threw away") == 3
    (_, thrown_in_step), (_, thrown_faster), (sent_at_once, thrown_at_once) = seconds(interrupted)
    assert thrown_in_step <= 0.3 and thrown_faster > 0.7
    assert sent_at_once == 5.0 and thrown_at_once > 2.0

    # However quickly the goodbye was sent, the hang-up waits until it was played.
    assert goodbye.count("hung up after") == 3
    in_step, faster, at_once = seconds(goodbye)
    assert at_once[0] < faster[0] < in_step[0]
    for _, hung_up_after, cut_off in (in_step, faster, at_once):
        assert hung_up_after >= 2.9
        assert cut_off <= 0.1


def test_production_ops_chapter_uses_public_health_metrics_and_durability_surfaces() -> None:
    chapter = FEATURE_LADDER / "11-production-ops"
    script = (chapter / "main.py").read_text(encoding="utf-8")
    readme = (chapter / "README.md").read_text(encoding="utf-8")

    for surface in (
        "VoiceServerConfig",
        "VoiceServerHealth",
        "record_request",
        "observe_connections_active",
        "observe_draining",
        "SqliteJournal",
        "ReadonlySqliteJournal",
        "sweep_crashed_journals",
        "JournalRecordKind",
        '"/health/ready?token=secret"',
    ):
        assert surface in script
    for concept in (
        "Treat operations as a contract",
        "Validation is a ladder, not one command",
        "Build once and run the installed artifact",
        "Liveness and readiness answer different questions",
        "Metrics are bounded; journals are forensic",
        "Durability includes crash recovery and retention",
        "Shutdown order is part of correctness",
        "Practice failure before production does it for you",
        "Ladder complete",
    ):
        assert concept in _prose(readme)


def test_production_ops_crash_keeps_all_but_the_last_batch_of_records() -> None:
    printed = _run_offline(FEATURE_LADDER / "11-production-ops" / "crash.py")
    values = [line.split("  ")[-1].strip() for line in printed.splitlines()]
    written, kept = int(values[0]), int(values[1])

    # A batch is at most 100 records, however slow the machine is.
    assert written - 100 <= kept <= written + 1
    assert kept > 0
    assert values[3].startswith("1, in crash-dumps")


def test_production_ops_checkpoint_runs_and_can_persist_a_clean_journal(tmp_path: Path) -> None:
    script = FEATURE_LADDER / "11-production-ops" / "main.py"
    env = {key: value for key, value in os.environ.items() if not key.endswith("_API_KEY")}
    result = script_runner.run(
        [sys.executable, str(script), "--data-dir", str(tmp_path)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )

    assert (
        "PASS policy: public bind has auth, capacity, and bounded drain windows" in result.stdout
    )
    assert (
        "PASS health: draining fails readiness and raw metric paths are rejected" in result.stdout
    )
    assert (
        "PASS durability: clean SQLite journal reopened as a read-only postmortem" in result.stdout
    )
    journal = tmp_path / "journals" / "chapter-11-ops-checkpoint.sqlite"
    assert journal.is_file()


def test_feature_scripts_do_not_import_easycat_internals() -> None:
    internal_imports: list[str] = []

    for script in FEATURE_LADDER.glob("[0-9][0-9]-*/*.py"):
        tree = ast.parse(script.read_text(encoding="utf-8"), filename=script.as_posix())
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom | ast.Import) or not node.lineno:
                continue
            modules = (
                [node.module]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
            )
            for module in modules:
                if (
                    module
                    and module.startswith("easycat.")
                    and any(part.startswith("_") for part in module.split("."))
                ):
                    internal_imports.append(
                        f"{script.relative_to(REPO_ROOT).as_posix()}:{node.lineno}: {module}"
                    )

    assert not internal_imports, "Feature lessons imported internals:\n" + "\n".join(
        internal_imports
    )


def test_feature_ladder_is_discoverable_from_public_docs_surfaces() -> None:
    root_readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    docs_readme = (REPO_ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    entries = {entry["path"]: entry for entry in _docs_entries()}

    assert "[EasyCat feature ladder](docs/using-easycat/)" in root_readme
    assert "[EasyCat feature ladder](using-easycat/)" in docs_readme
    assert entries["docs/using-easycat/"]["diataxis"] == "tutorial"
    assert entries["docs/using-easycat/"]["audience"] == "learners"
    assert (
        "uv run python docs/using-easycat/00-first-voice-app/main.py"
        in entries["docs/using-easycat/"]["commands"]
    )
    for chapter in _chapter_dirs():
        route = entries[f"docs/using-easycat/{chapter.name}/"]
        assert route["diataxis"] == "tutorial", chapter.name
        assert route["audience"] == "learners", chapter.name
    assert entries["docs/using-easycat/00-first-voice-app/"]["diataxis"] == "tutorial"
    runtime_modes = entries["docs/using-easycat/01-runtime-modes/"]
    assert runtime_modes["diataxis"] == "tutorial"
    assert runtime_modes["audience"] == "learners"
    assert (
        "uv run python docs/using-easycat/01-runtime-modes/main.py browser"
        in runtime_modes["commands"]
    )
    providers = entries["docs/using-easycat/02-providers-and-voices/"]
    assert providers["diataxis"] == "tutorial"
    assert providers["audience"] == "learners"
    assert (
        "uv run python docs/using-easycat/02-providers-and-voices/main.py list"
        in providers["commands"]
    )
    conversation = entries["docs/using-easycat/03-conversation-controls/"]
    assert (
        "uv run python docs/using-easycat/03-conversation-controls/main.py balanced"
        in conversation["commands"]
    )
    tools = entries["docs/using-easycat/04-tools-actions/"]
    assert "uv run python docs/using-easycat/04-tools-actions/main.py preview" in tools["commands"]
    bridges = entries["docs/using-easycat/05-agent-bridges/"]
    assert (
        "uv run python docs/using-easycat/05-agent-bridges/main.py matrix" in bridges["commands"]
    )
    session_control = entries["docs/using-easycat/06-session-control/"]
    assert (
        "uv run python docs/using-easycat/06-session-control/main.py text"
        in session_control["commands"]
    )
    observability = entries["docs/using-easycat/07-observability/"]
    assert (
        "uv run python docs/using-easycat/07-observability/main.py pair .easycat/tutorial/ch07"
        in observability["commands"]
    )
    testing_evals = entries["docs/using-easycat/08-testing-evals/"]
    assert "uv run python docs/using-easycat/08-testing-evals/main.py" in testing_evals["commands"]
    multi_caller = entries["docs/using-easycat/09-multi-caller/"]
    assert "uv run python docs/using-easycat/09-multi-caller/main.py" in multi_caller["commands"]
    telephony = entries["docs/using-easycat/10-telephony/"]
    assert "uv run python docs/using-easycat/10-telephony/main.py" in telephony["commands"]
    production_ops = entries["docs/using-easycat/11-production-ops/"]
    assert (
        "uv run python docs/using-easycat/11-production-ops/main.py" in production_ops["commands"]
    )
