"""Plan 12 — JSON envelope stability.

Every ``--json`` output shares a versioned envelope:

    {"schema_version": 1, "command": "...", "status": "ok"|"error", ...}

These tests walk the primary CLI JSON command families and high-risk aliases,
checking the envelope shape against a single schema. Command-specific suites
cover deeper payload behavior for individual subcommands. Drift here is a
breaking change for coding-agent consumers.

See ``TEST_PLANS.md`` §12.
"""

from __future__ import annotations

import ast
import json
import shlex
import zipfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli.scaffold import init as init_module
from easycat.debug.bundle import FORMAT_VERSION


def _assert_envelope(payload: dict, command: str, status: str = "ok") -> None:
    assert payload.get("schema_version") == 1, payload
    assert payload.get("command") == command, payload
    assert payload.get("status") == status, payload


def _make_bundle(path: Path, records: list[dict]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(
                {
                    "format_version": FORMAT_VERSION,
                    "provider_versions": {"stt": "openai-realtime-1.0"},
                    "replay_entry_points": [{"sequence": 7, "stage": "stt", "unit_id": "u1"}],
                }
            ),
        )
        zf.writestr("journal.ndjson", "\n".join(json.dumps(record) for record in records))


def test_explain_single_code_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["explain", "E101", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "explain")
    assert payload["code"] == "EASYCAT_E101"
    # Required docs fields.
    for key in ("headline", "cause", "fix"):
        assert key in payload


def test_explain_list_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["explain", "--list", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "explain")
    assert isinstance(payload["codes"], list)
    assert isinstance(payload["meta"], list)
    assert all("code" in c for c in payload["codes"])


def test_explain_meta_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["explain", "init-schema", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "explain")
    assert payload["slug"] == "init-schema"


def test_explain_unknown_code_error_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["explain", "E999", "--json"])
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "explain", status="error")
    assert payload["code"] == "EASYCAT_E501"
    assert "Unknown error code" in payload["message"]
    assert "easycat explain --list" in payload["fix"]
    assert payload["context"] == {"code": "E999"}
    assert payload["query"] == "E999"
    assert payload["exit_code"] == 2


def test_explain_usage_error_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["explain", "--json"])

    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "explain", status="error")
    assert payload["exit_code"] == 2
    assert "Pass an error code" in payload["message"]
    assert "code" not in payload
    assert "fix" not in payload
    assert "context" not in payload


def test_init_envelope(cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(init_module, "_editable_easycat_source", lambda: None)
    result = cli.invoke(
        app,
        [
            "init",
            "demo",
            "--config",
            json.dumps({"schema_version": 1, "template": "text-chat"}),
            "--no-git",
            "--json",
        ],
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "init")
    assert payload["template"] == "text-chat"
    assert payload["pyproject_name"] == "demo"
    assert isinstance(payload["files"], list)
    assert isinstance(payload["agent_lines"], int)
    assert isinstance(payload["git"], bool)
    assert payload["easycat_source"] is None
    assert payload["easycat_git"] is None
    assert payload["easycat_git_rev"] is None
    assert payload["run_command"] == "uv run --env-file .env python agent.py"
    assert payload["check_command"] == "uv run ruff check agent.py"
    assert payload["fix_command"] == "uv run ruff check --fix agent.py"
    assert payload["next_step_commands"] == [
        f"cd {shlex.quote(str(tmp_path / 'demo'))}",
        "cp .env.example .env",
        "uv sync",
        "uv run easycat doctor --env-file .env",
        "uv run easycat doctor --env-file .env --json",
        "uv run ruff check agent.py",
        "uv run ruff check --fix agent.py",
        "uv run easycat explain json-schema",
        "uv run --env-file .env python agent.py",
    ]
    assert "after cd into the scaffolded project" in payload["command_note"]
    assert "fix_command run after cd into the scaffolded project" in payload["command_note"]


def test_init_list_templates_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["init", "--list-templates", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "init")
    assert isinstance(payload["templates"], list)
    assert isinstance(payload["catalog"], list)
    assert "installed CLI form" in payload["command_note"]
    assert "repository root" in payload["command_note"]
    assert "after cd into the scaffolded project" in payload["command_note"]
    required_keys = {
        "name",
        "mode",
        "transport",
        "framework",
        "best_for",
        "base_extras",
        "base_requirement",
        "required_env",
        "optional_env",
        "files",
        "description",
        "create_command",
        "repo_create_command",
        "next_step_commands",
        "run_command",
        "check_command",
        "fix_command",
    }
    for entry in payload["catalog"]:
        assert required_keys <= set(entry)
        assert entry["create_command"] == f"easycat init my-agent --template {entry['name']}"
        assert entry["repo_create_command"] == (
            f"uv run easycat init my-agent --template {entry['name']}"
        )
        assert entry["next_step_commands"] == [
            "cd my-agent",
            "cp .env.example .env",
            "uv sync",
            "uv run easycat doctor --env-file .env",
            "uv run easycat doctor --env-file .env --json",
            entry["check_command"],
            entry["fix_command"],
            "uv run easycat explain json-schema",
            entry["run_command"],
        ]
        assert entry["run_command"].startswith("uv run ")
        assert entry["check_command"].startswith("uv run ruff check ")
        assert entry["fix_command"].startswith("uv run ruff check --fix ")
        assert isinstance(entry["best_for"], str)
        assert entry["best_for"]
        assert isinstance(entry["base_extras"], list)
        assert entry["base_extras"]
        assert entry["base_requirement"].startswith("easycat[")
        assert entry["base_requirement"].endswith(f"]>={init_module._easycat_version_floor()}")
        assert isinstance(entry["required_env"], list)
        assert entry["required_env"]
        assert isinstance(entry["optional_env"], list)
        assert isinstance(entry["files"], list)
        assert "README.md" in entry["files"]


def test_init_error_envelope(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = cli.invoke(app, ["init", "demo", "--config", "not json", "--json"])
    assert result.exit_code == 4
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "init", status="error")
    assert payload["code"] == "EASYCAT_E102"
    assert payload["fix"]
    assert "easycat explain init-schema" in payload["fix"]
    assert payload["exit_code"] == 4


@pytest.mark.parametrize(
    ("config", "message_fragment"),
    [
        (
            '{"schema_version":' + ("9" * 5000) + ',"template":"text-chat"}',
            "not valid JSON",
        ),
        (
            (
                '{"schema_version":1,"template":"text-chat","tools":'
                + ("[" * 10_000)
                + '"lookup"'
                + ("]" * 10_000)
                + "}"
            ),
            None,
        ),
    ],
    ids=["oversized-integer", "excessive-nesting"],
)
def test_init_decoder_resource_errors_use_error_envelope(
    cli: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    message_fragment: str | None,
) -> None:
    monkeypatch.chdir(tmp_path)

    result = cli.invoke(app, ["init", "demo", "--config", config, "--no-git", "--json"])

    assert result.exit_code == 4
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "init", status="error")
    assert payload["code"] == "EASYCAT_E102"
    if message_fragment is not None:
        assert message_fragment in payload["message"]
    assert payload["exit_code"] == 4


def test_init_usage_error_envelope(cli: CliRunner) -> None:
    result = cli.invoke(app, ["init", "--json"])
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "init", status="error")
    assert payload["exit_code"] == 2
    assert "Missing argument 'NAME'" in payload["message"]
    assert "code" not in payload
    assert "fix" not in payload
    assert "context" not in payload


def test_doctor_ok_envelope(cli: CliRunner, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("OPENAI_API_KEY", "DEEPGRAM_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setenv("NO_COLOR", "1")

    def fake_head(url, **kw):
        class _R:
            status_code = 200

        return _R()

    monkeypatch.setattr("httpx.head", fake_head)
    result = cli.invoke(app, ["doctor", "--provider", "openai", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "doctor")
    assert payload["environment"] == "dev"
    # Every check row has the required shape.
    for check in payload["checks"]:
        assert {"name", "status", "detail", "requirement"} <= set(check)


def test_doctor_error_envelope(
    cli: CliRunner, empty_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_head(url, **kw):
        class _R:
            status_code = 200

        return _R()

    monkeypatch.setattr("httpx.head", fake_head)
    result = cli.invoke(app, ["doctor", "--provider", "openai", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "doctor", status="error")


def test_doctor_usage_error_envelope(cli: CliRunner, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("OPENAI_API_KEY sk-stub\n", encoding="utf-8")

    result = cli.invoke(app, ["doctor", "--env-file", str(env_file), "--json"])

    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "doctor", status="error")
    assert payload["exit_code"] == 2
    assert "Invalid --env-file" in payload["message"]
    assert "code" not in payload
    assert "fix" not in payload
    assert "context" not in payload


def test_bundles_list_envelope(cli: CliRunner, tmp_path: Path) -> None:
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    _make_bundle(recordings / "one.zip", [{"sequence": 1, "name": "TurnStarted"}])

    result = cli.invoke(app, ["bundles", "list", "--path", str(tmp_path), "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "bundles_list")
    assert payload["scanned"] == str(tmp_path)
    assert len(payload["bundles"]) == 1


def test_bundles_show_and_inspect_envelopes(cli: CliRunner, tmp_path: Path) -> None:
    bundle = tmp_path / "demo.zip"
    _make_bundle(
        bundle,
        [
            {
                "sequence": 1,
                "name": "TurnStarted",
                "turn_id": "t1",
                "session_id": "sess-xyz",
            }
        ],
    )

    show = cli.invoke(app, ["bundles", "show", str(bundle), "--json"])
    inspect = cli.invoke(app, ["inspect", str(bundle), "--json"])

    assert show.exit_code == 0
    show_payload = json.loads(show.stdout)
    _assert_envelope(show_payload, "bundles_show")
    assert show_payload["path"] == str(bundle)
    assert show_payload["session_id"] == "sess-xyz"

    assert inspect.exit_code == 0
    inspect_payload = json.loads(inspect.stdout)
    _assert_envelope(inspect_payload, "bundles_show")
    assert inspect_payload == show_payload


def test_bundles_show_error_envelope(cli: CliRunner, tmp_path: Path) -> None:
    missing = tmp_path / "missing.zip"

    result = cli.invoke(app, ["bundles", "show", str(missing), "--json"])

    assert result.exit_code == 5
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "bundles_show", status="error")
    assert payload["path"] == str(missing)
    assert payload["exit_code"] == 5
    assert "Bundle not found" in payload["message"]
    assert "code" not in payload
    assert "fix" not in payload
    assert "context" not in payload


def test_bundles_export_envelope(cli: CliRunner, tmp_path: Path) -> None:
    bundle = tmp_path / "demo.zip"
    output = tmp_path / "pack"
    _make_bundle(bundle, [{"sequence": 1, "name": "TurnStarted", "session_id": "sess-xyz"}])

    result = cli.invoke(app, ["bundles", "export", str(bundle), "--output", str(output), "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "bundles_export")
    assert payload["output_path"] == str(output)
    assert payload["target"] == "claude-code"
    assert set(payload["files"]) == {"README.md", "summary.json", "timeline.md", "timeline.jsonl"}


def test_bundles_export_error_envelope(cli: CliRunner, tmp_path: Path) -> None:
    bundle = tmp_path / "demo.zip"
    output = tmp_path / "pack"
    output.mkdir()
    _make_bundle(bundle, [{"sequence": 1, "name": "TurnStarted", "session_id": "sess-xyz"}])

    result = cli.invoke(
        app,
        ["bundles", "export", str(bundle), "--output", str(output), "--json"],
    )

    assert result.exit_code == 101
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "bundles_export", status="error")
    assert payload["output_path"] == str(output)
    assert payload["exit_code"] == 101
    assert "already exists" in payload["message"]
    assert "code" not in payload
    assert "fix" not in payload
    assert "context" not in payload


def test_replay_envelope(cli: CliRunner, tmp_path: Path) -> None:
    bundle = tmp_path / "demo.zip"
    _make_bundle(
        bundle,
        [
            {
                "sequence": 1,
                "kind": "event",
                "name": "stage_start",
                "turn_id": "t1",
                "session_id": "sess-xyz",
                "data": {"stage": "stt"},
            },
            {
                "sequence": 2,
                "kind": "event",
                "name": "stage_end",
                "turn_id": "t1",
                "session_id": "sess-xyz",
                "data": {"stage": "stt"},
            },
        ],
    )

    result = cli.invoke(app, ["replay", str(bundle), "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "replay")
    assert payload["fidelity_requested"] == "artifact"
    assert payload["frames"] == 2
    assert payload["stages"] == ["stt"]


def test_replay_error_envelope(cli: CliRunner, tmp_path: Path) -> None:
    bundle = tmp_path / "tool.zip"
    _make_bundle(
        bundle,
        [
            {
                "sequence": 1,
                "kind": "framework_transition",
                "name": "tool_call_started",
                "turn_id": "t1",
                "session_id": "sess-xyz",
                "data": {"phase": "tool_call", "tool_name": "get_weather", "call_id": "c1"},
            }
        ],
    )

    result = cli.invoke(app, ["replay", str(bundle), "--json"])

    assert result.exit_code == 6
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "replay", status="error")
    assert payload["path"] == str(bundle)
    assert payload["exit_code"] == 6
    assert "Replay blocked" in payload["message"]
    assert "code" not in payload
    assert "fix" not in payload
    assert "context" not in payload


def _json_command_paths() -> list[tuple[str, ...]]:
    """Walk the registered CLI tree, returning every command exposing ``--json``.

    Each entry is the command path as a tuple of names (e.g. ``("plan",)`` or
    ``("bundles", "list")``). A command is included when any of its params
    declares the ``--json`` flag.
    """
    from typer.main import get_command

    from easycat.cli._app import _register_commands

    _register_commands()
    root = get_command(app)

    found: list[tuple[str, ...]] = []

    def _walk(command: Any, path: tuple[str, ...]) -> None:
        # Typer vendors its own Click, so an isinstance check against ``click.Group``
        # would miss every command group.
        subcommands = getattr(command, "commands", None)
        if subcommands is not None:
            for name, sub in subcommands.items():
                _walk(sub, (*path, name))
            return
        has_json = any("--json" in (p.opts or []) for p in command.params)
        if has_json:
            found.append(path)

    for name, sub in root.commands.items():
        _walk(sub, (name,))
    return found


# ``--json`` commands without an envelope assertion of their own in this file.
# ``inspect`` is an alias of ``bundles show`` and emits its ``"bundles_show"``
# token. ``tests/cli/test_bundles.py`` asserts the ``journal`` envelopes. Do not
# add commands here: give a new one a real envelope assertion.
_LEGACY_JSON_COMMANDS_WITHOUT_ENVELOPE_ASSERTION = frozenset(
    {
        "diff",
        "tail",
        "inspect",
        "latency",
        "journal_follow",
        "journal_grep",
        "journal_promote",
    }
)


def _asserted_envelope_command_tokens() -> set[str]:
    """Command tokens with a real ``_assert_envelope(payload, "<cmd>")`` call.

    Parsed via AST (the ``command`` is the 2nd positional arg) so an incidental
    substring — a docstring word, an unrelated dict key like ``"plan"`` — cannot
    satisfy the coverage guard vacuously the way a raw ``in source`` check could.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    tokens: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != "_assert_envelope":
            continue
        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
            value = node.args[1].value
            if isinstance(value, str):
                tokens.add(value)
    return tokens


def test_every_json_command_has_an_envelope_assertion() -> None:
    """A new ``--json`` command must carry an explicit envelope assertion here.

    ``tests/cli/test_json_schema.py`` is the ONLY guard that exercises the
    ``--json`` envelope, and it has no registry walk — so a new ``--json``
    command would otherwise slip past uncovered. This walks the CLI tree and
    fails when a ``--json``-capable command lacks an ``_assert_envelope(payload,
    "<command>")`` (or ``"<group>_<sub>"``) call in this file (matched by AST,
    not substring, so the assertion must be real). A small allow-list of legacy
    commands that predate the guard is excluded; new commands must not be added.
    """
    asserted = _asserted_envelope_command_tokens()
    missing: list[str] = []
    for path in _json_command_paths():
        # The envelope of ``easycat bundles list`` names the command ``bundles_list``.
        command_token = "_".join(path)
        if command_token in _LEGACY_JSON_COMMANDS_WITHOUT_ENVELOPE_ASSERTION:
            continue
        if command_token not in asserted:
            missing.append(command_token)
    assert not missing, (
        "These --json commands have no envelope assertion in test_json_schema.py: "
        + ", ".join(sorted(missing))
    )


def _write_plan_manifest(
    tmp_path: Path, *, vad: str = "silero", transport: str = "webrtc"
) -> Path:
    manifest = tmp_path / "easycat.toml"
    manifest.write_text(
        "\n".join(
            [
                "[project]",
                'name = "plan-test"',
                "",
                "[server]",
                'auth = "bearer-env:EASYCAT_SERVE_TOKEN"',
                "",
                "[voice.default]",
                f'transport = "{transport}"',
                'stt = "openai/realtime"',
                'tts = "openai"',
                f'vad = "{vad}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return manifest


def test_plan_envelope(cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The manifest selects openai (stt/tts), silero (vad), and webrtc (transport);
    # asserting no blocking errors requires those extras installed. Project CI's
    # quick lane runs without extras, so skip there rather than fail.
    pytest.importorskip("openai")
    pytest.importorskip("onnxruntime")
    pytest.importorskip("aiortc")
    manifest = _write_plan_manifest(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "plan")
    assert payload["profile"] == "default"
    # selected is keyed by role, each carrying the ProviderSelection fields.
    selected = payload["selected"]
    assert set(selected) == {
        "stt",
        "tts",
        "vad",
        "transport",
        "agent",
        "noise_reducer",
        "echo_canceller",
    }
    for role, selection in selected.items():
        assert selection["role"] == role
        for key in ("provider", "config_type", "extra", "required_env", "capabilities"):
            assert key in selection
        assert isinstance(selection["capabilities"], list)
    assert isinstance(payload["missing_env"], list)
    assert isinstance(payload["missing_extras"], list)
    assert isinstance(payload["missing_backends"], list)
    assert isinstance(payload["warnings"], list)
    assert isinstance(payload["blocking_errors"], list)
    assert payload["has_blocking_errors"] is False


@pytest.mark.usefixtures("sdk_only_vad")
def test_plan_envelope_reports_missing_backends_without_extras(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extras-free peer of ``test_plan_envelope``.

    ``test_plan_envelope`` is gated on three ``importorskip`` calls and SKIPS in
    a dev-group-only environment (``just check``, ``just test-fast``), so
    it gates nothing about the plan envelope there. ``websocket`` + ``acmevad``
    need no installed extra at all, so this row runs everywhere — and it is the
    one that pins the ``missing_backends`` key, whose whole point is a selection
    that has no extra to be missing.

    The probe seam is forced rather than trusted: a machine that HAS the
    SDK would otherwise report a ready plan.
    """
    manifest = _write_plan_manifest(tmp_path, vad="acmevad", transport="websocket")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setattr(
        "easycat.planning._resolution._default_module_available",
        lambda name: name != "acme_vad_sdk",
    )

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "plan")
    assert payload["missing_backends"] == ["vad:acmevad"]
    assert payload["missing_extras"] == []
    assert "missing_backend:vad:acmevad" in payload["blocking_errors"]
    assert payload["has_blocking_errors"] is True


def test_plan_missing_manifest_error_envelope(cli: CliRunner, tmp_path: Path) -> None:
    missing = tmp_path / "nope.toml"

    result = cli.invoke(app, ["plan", "--manifest", str(missing), "--json"])

    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "plan", status="error")
    assert payload["code"] == "EASYCAT_E601"
    assert payload["exit_code"] != 0


def test_plan_unknown_profile_error_envelope(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_plan_manifest(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--profile", "nope", "--json"])

    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "plan", status="error")
    assert payload["code"] == "EASYCAT_E602"


def test_plan_unresolvable_backend_error_envelope(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unknown vad backend makes the planner RAISE a bare ValueError; the CLI
    # must surface a clean coded E602 envelope, not a raw traceback.
    manifest = _write_plan_manifest(tmp_path, vad="silro")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    _assert_envelope(payload, "plan", status="error")
    assert payload["code"] == "EASYCAT_E602"


def test_stdout_is_parseable_json_even_with_stderr_noise(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The contract is ``stdout = json, stderr = logs``.  A consumer
    should be able to ``| jq`` the output without parsing errors even
    if stderr carries progress/logs.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_COLOR", "1")
    result = cli.invoke(app, ["explain", "E101", "--json"])
    # Pure JSON stdout — json.loads must succeed without stripping.
    json.loads(result.stdout)
