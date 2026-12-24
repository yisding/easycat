"""Focused CLI ergonomics tests for ``easycat plan``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.errors import EASYCAT_E501
from easycat.planning import selection


def test_plan_help_renders_profile_table_literally(cli: CliRunner) -> None:
    result = cli.invoke(app, ["plan", "--help"])
    help_text = " ".join(result.stdout.split())

    assert result.exit_code == 0
    assert "Voice profile table to plan" in help_text
    # The example must be the value ``--profile`` actually takes: profiles are
    # keyed by the bare name, so ``--profile voice.default`` raises
    # EASYCAT_E602 "unknown profile". It must also carry no square brackets —
    # Rich reads them as style tags and eats them out of the rendered help,
    # which is what "The to plan" guards against.
    assert "for example, default" in help_text
    assert "voice.default" not in help_text
    assert "The to plan" not in help_text


def _write_backend_manifest(tmp_path: Path, *, vad: str) -> Path:
    """A profile with no install-extra dependency other than the VAD backend.

    ``transport = "websocket"`` on purpose: the default ``local`` transport pulls
    an unrelated ``local`` extra on a dev-group-only machine, which would put a
    second red line in the output and make the assertions ambiguous.
    """
    manifest = tmp_path / "easycat.toml"
    manifest.write_text(
        "\n".join(
            [
                "[project]",
                'name = "plan-human-test"',
                "",
                "[voice.default]",
                'transport = "websocket"',
                'stt = "openai/realtime"',
                'tts = "openai"',
                f'vad = "{vad}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return manifest


@pytest.mark.usefixtures("sdk_only_vad")
def test_plan_human_output_prints_missing_backends(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected backend the session cannot construct gets its own red line.

    The SDK ships no PyPI package, so there is no extra to name on the
    ``missing extras:`` line — without a line of its own the operator would see a
    ``blocked`` status with nothing explaining it.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setattr(
        "easycat.planning._resolution._default_module_available",
        lambda name: name != "acme_vad_sdk",
    )

    result = cli.invoke(
        app, ["plan", "--manifest", str(_write_backend_manifest(tmp_path, vad="acmevad"))]
    )

    assert result.exit_code == 0, result.stdout
    output = " ".join(result.stdout.split())
    assert "missing backends: vad:acmevad" in output
    assert "status: blocked" in output


@pytest.mark.usefixtures("sdk_only_vad")
def test_plan_human_output_omits_missing_backends_when_there_are_none(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: the line is conditional, like its missing-extras sibling."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setattr(
        "easycat.planning._resolution._default_module_available", lambda _name: True
    )

    result = cli.invoke(
        app, ["plan", "--manifest", str(_write_backend_manifest(tmp_path, vad="acmevad"))]
    )

    assert result.exit_code == 0, result.stdout
    output = " ".join(result.stdout.split())
    assert "missing backends:" not in output
    assert "status: ready" in output


def _write_manifest(tmp_path: Path, body: str) -> Path:
    manifest = tmp_path / "easycat.toml"
    manifest.write_text(
        '[project]\nname = "plan-cli"\n\n[voice.default]\ntransport = "webrtc"\n' + body,
        encoding="utf-8",
    )
    return manifest


def test_plan_uses_the_shared_profile_resolution(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-1: ``plan`` no longer owns a private exception -> code mapping."""
    manifest = _write_manifest(tmp_path, "")

    def sentinel(*_args: object, **_kwargs: object) -> None:
        raise EASYCAT_E501(code="dx2-sentinel")

    monkeypatch.setattr(selection, "plan_selected_profile", sentinel)

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    assert result.exit_code != 0
    assert json.loads(result.stdout)["code"] == "EASYCAT_E501"


def test_plan_unresolvable_backend_reports_e602(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-2: redaction must not eat the useful part of the planner message."""
    manifest = _write_manifest(tmp_path, 'vad = "silro"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    payload = json.loads(result.stdout)
    assert payload["code"] == "EASYCAT_E602"
    assert payload["context"]["path"] == "[voice.default]"
    assert "silro" in payload["message"]


def test_non_utf8_manifest_reports_e602_envelope_like_invalid_toml(
    cli: CliRunner, tmp_path: Path
) -> None:
    """A non-UTF-8 manifest gets the same E602 envelope/exit as invalid TOML.

    It used to crash ``plan``/``doctor --json`` with an uncaught
    ``UnicodeDecodeError``, exit 1 and an empty stdout.
    """
    bad_encoding = tmp_path / "latin1" / "easycat.toml"
    bad_encoding.parent.mkdir()
    bad_encoding.write_bytes(
        b'[project]\nname = "Z\xfcrich"\n[voice.default]\ntransport = "webrtc"\n'
    )
    bad_syntax = tmp_path / "syntax" / "easycat.toml"
    bad_syntax.parent.mkdir()
    bad_syntax.write_text("[server\nport = ", encoding="utf-8")

    reference = cli.invoke(app, ["plan", "--manifest", str(bad_syntax), "--json"])
    for command in ("plan", "doctor"):
        result = cli.invoke(app, [command, "--manifest", str(bad_encoding), "--json"])
        payload = json.loads(result.stdout)
        assert payload["status"] == "error"
        assert payload["code"] == "EASYCAT_E602"
        assert "not valid UTF-8" in payload["message"]
        assert payload["exit_code"] == result.exit_code == reference.exit_code


def test_plan_unknown_provider_still_exits_two_with_e104(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-3: a coded planner error keeps its own code and exit."""
    manifest = _write_manifest(tmp_path, 'stt = "opnai"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    assert result.exit_code == 2
    assert json.loads(result.stdout)["code"] == "EASYCAT_E104"
    assert "Traceback" not in result.stdout


def test_plan_error_redacts_a_secret_shaped_manifest_value(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-4: a secret inside an exception cause must not reach stdout."""
    secret = "sk-live-abcdef1234567890abcdef"
    manifest = _write_manifest(tmp_path, f'vad = "{secret}"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    payload = json.loads(result.stdout)
    assert payload["code"] == "EASYCAT_E602"
    assert secret not in result.stdout
    assert "[REDACTED_SECRET]" in payload["message"]


# ── DX2 PR2: the coded ``issues`` array on every plan surface ──────────


#: The three keys ``json_envelope`` stamps on every command payload; the plan
#: body keys are everything else.
_ENVELOPE_KEYS = frozenset({"schema_version", "command", "status"})


def _pin_extras(monkeypatch: pytest.MonkeyPatch, *absent: str) -> None:
    """Pin extras availability TOTALLY at the planner's single private seam.

    Extras availability is environment-dependent, so a test about coded issues
    must pin it at the single private seam every extra check flows through.
    Everything not named in *absent* reads as PRESENT — delegating the rest to
    the real ``find_spec`` (the shape this file used to have) would let an
    unrelated uninstalled extra add a row to an equality assertion, so a case
    could only go red for the defect it is about in some lanes.
    """
    from easycat.planning import _resolution

    missing = set(absent)
    monkeypatch.setattr(
        _resolution, "_default_module_available", lambda module: module not in missing
    )


def test_plan_json_adds_issues_without_changing_existing_keys(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-1: the eight existing keys keep their shape; ``issues`` is additive."""
    manifest = _write_manifest(tmp_path, 'stt = "deepgram"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    _pin_extras(monkeypatch)

    payload = json.loads(cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"]).stdout)

    # EQUALITY, not containment: a renamed, dropped, or accidentally-added
    # top-level key is exactly the regression this test is named for, and the
    # server-side half of the same contract
    # (``test_plan_payload_shares_the_cli_body_keys``) is pinned this strongly.
    assert set(payload) - _ENVELOPE_KEYS == {
        "profile",
        "selected",
        "missing_env",
        "missing_extras",
        "missing_backends",
        "warnings",
        "blocking_errors",
        "has_blocking_errors",
        "issues",
    }
    assert _ENVELOPE_KEYS <= set(payload)
    assert payload["blocking_errors"] == ["missing_env:DEEPGRAM_API_KEY"]
    assert payload["has_blocking_errors"] is True
    assert payload["selected"]["stt"]["required_env"] == "DEEPGRAM_API_KEY"


def test_plan_issues_name_role_field_and_code(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-2: a missing credential and a missing extra each carry role + code."""
    manifest = _write_manifest(tmp_path, 'stt = "deepgram"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    _pin_extras(monkeypatch, "aiortc")

    payload = json.loads(cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"]).stdout)
    by_field = {issue["field"]: issue for issue in payload["issues"]}

    credential = by_field["DEEPGRAM_API_KEY"]
    assert credential["role"] == "stt"
    assert credential["code"] == "EASYCAT_E203"
    assert credential["reason"] == "missing_env"
    assert credential["severity"] == "blocking"
    assert credential["fix"]

    extra = by_field["webrtc"]
    assert extra["role"] == "transport"
    assert extra["code"] == "EASYCAT_E202"
    assert extra["reason"] == "missing_extra"


def test_plan_human_output_names_code_and_fix(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-3: the terminal surface prints the code and the fix, not just a token."""
    manifest = _write_manifest(tmp_path, 'stt = "deepgram"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    _pin_extras(monkeypatch)

    result = cli.invoke(app, ["plan", "--manifest", str(manifest)])
    output = " ".join(result.stdout.split())

    assert "missing env: DEEPGRAM_API_KEY" in output
    assert "status: blocked" in output
    assert "EASYCAT_E203 DEEPGRAM_API_KEY (stt):" in output
    assert "Fix:" in output


def test_plan_human_output_renders_warning_issues(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-3d: a warning-severity issue must not vanish from the human output.

    An unset ``[server] auth`` reference is warning-severity, so it never
    reaches ``plan.warnings``. Dropped from the issue loop as well, the default
    surface printed ``status: ready`` and nothing else while ``--json``
    reported the missing server credential.
    """
    manifest = tmp_path / "easycat.toml"
    manifest.write_text(
        '[project]\nname = "plan-cli"\n\n[server]\nauth = "bearer-env:SRV_TOK"\n'
        '\n[voice.default]\ntransport = "webrtc"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.delenv("SRV_TOK", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    _pin_extras(monkeypatch)

    output = " ".join(cli.invoke(app, ["plan", "--manifest", str(manifest)]).stdout.split())

    assert "status: ready" in output
    assert "EASYCAT_E604 SRV_TOK" in output


def test_plan_human_output_survives_bracketed_fields_and_fixes(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-3b: Rich must not eat ``[voice.default]`` or ``easycat[webrtc]``.

    Both DX2 headline shapes carry square brackets, which Rich reads as style
    tags unless every interpolation is escaped. Unescaped, the E202 row prints
    the copy-pasteable command ``uv add 'easycat'`` — which installs EasyCat
    WITHOUT the extra the row is about — and the E602 row loses its field
    entirely.
    """
    manifest = tmp_path / "easycat.toml"
    manifest.write_text(
        '[project]\nname = "plan-cli"\n\n[voice.default]\ntransport = "twilio"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setenv("NO_COLOR", "1")
    _pin_extras(monkeypatch, "twilio")

    output = " ".join(cli.invoke(app, ["plan", "--manifest", str(manifest)]).stdout.split())

    # The missing-extra row's fix must stay installable verbatim.
    assert "EASYCAT_E202 telephony (transport):" in output
    assert "uv add 'easycat[telephony]'" in output
    # The incomplete-selection row must keep its manifest-table field.
    assert "EASYCAT_E602 [voice.default] (-):" in output
    assert "`[voice.default]`" in output


def test_plan_human_output_does_not_crash_on_a_bracket_shaped_detail(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-3c: a closing-tag-shaped substring must not raise ``MarkupError``."""
    from easycat.errors import SetupIssue

    manifest = _write_manifest(tmp_path, "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setenv("NO_COLOR", "1")
    _pin_extras(monkeypatch)
    monkeypatch.setattr(
        selection,
        "plan_issues",
        lambda _plan: [
            SetupIssue(code="EASYCAT_E602", reason="incomplete_selection", field="[/]", detail="x")
        ],
    )

    result = cli.invoke(app, ["plan", "--manifest", str(manifest)])

    assert result.exit_code == 0
    assert "EASYCAT_E602 [/] (-): x" in " ".join(result.stdout.split())


def test_plan_reports_an_incomplete_phone_profile(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-4: a phone profile with no token is blocked, not silently ready."""
    manifest = tmp_path / "easycat.toml"
    manifest.write_text(
        '[project]\nname = "plan-cli"\n\n[voice.default]\ntransport = "twilio"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    # Fake the phone extras present so the redness proves the missing TOKEN,
    # not a missing install extra.
    _pin_extras(monkeypatch)

    payload = json.loads(cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"]).stdout)

    assert payload["has_blocking_errors"] is True
    assert "incomplete_selection:[voice.default]" in payload["blocking_errors"]
    assert not [err for err in payload["blocking_errors"] if err.startswith("missing_extra:")]
    incomplete = [i for i in payload["issues"] if i["reason"] == "incomplete_selection"]
    assert [issue["code"] for issue in incomplete] == ["EASYCAT_E602"]
    assert "TWILIO_STREAM_TOKEN_SECRET" in incomplete[0]["detail"]
    # The fix must address THIS defect, not E602's code-wide "pick a known
    # transport" advice — the transport is already valid.
    assert "token = 'bearer-env:TWILIO_STREAM_TOKEN_SECRET'" in incomplete[0]["fix"]
    assert "needs a known `transport`" not in incomplete[0]["fix"]


def test_plan_exit_code_is_zero_with_blocking_errors(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-5: pins today's verified behavior so a future change is deliberate."""
    manifest = _write_manifest(tmp_path, 'stt = "deepgram"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)

    result = cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["has_blocking_errors"] is True


@pytest.mark.usefixtures("sdk_only_vad")
def test_plan_codes_a_missing_backend_on_both_surfaces(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-7 (#1155): the backend gap gets the same coded row as a key or extra.

    ``missing backends:`` used to print alone under ``status: blocked`` with
    ``issues: []`` next to it in ``--json`` — the one blocking cause with no
    code, no role, and no fix.
    """
    manifest = _write_backend_manifest(tmp_path, vad="acmevad")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.setenv("NO_COLOR", "1")
    _pin_extras(monkeypatch, "acme_vad_sdk")

    payload = json.loads(cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"]).stdout)
    output = " ".join(cli.invoke(app, ["plan", "--manifest", str(manifest)]).stdout.split())

    assert payload["missing_backends"] == ["vad:acmevad"]
    assert payload["blocking_errors"] == ["missing_backend:vad:acmevad"]
    (issue,) = payload["issues"]
    assert set(issue) == {"code", "reason", "severity", "field", "role", "detail", "fix"}
    assert issue["code"] == "EASYCAT_E211"
    assert issue["reason"] == "missing_backend"
    assert issue["severity"] == "blocking"
    assert issue["field"] == "vad:acmevad"
    assert issue["role"] == "vad"
    assert "acmevad" in issue["detail"]
    # The human surface prints the code row beneath its red gap line, exactly
    # as it does for a missing key or extra.
    assert "missing backends: vad:acmevad" in output
    assert "status: blocked" in output
    assert "EASYCAT_E211 vad:acmevad (vad):" in output
    # ...and the fix names the SDK, not an extra the backend does not declare.
    assert "Fix: Install the acmevad SDK" in output
    assert "uv add" not in output


@pytest.mark.usefixtures("sdk_only_vad")
def test_plan_and_doctor_report_the_same_missing_backend(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-8 (#1155): the backend gap keeps the one-cause-one-code invariant.

    The peer of :func:`test_plan_and_doctor_report_the_same_cause` for the gap
    that had no code at all: plan, doctor, and ``/plan`` must agree on
    ``EASYCAT_E211``, the role, and the ``role:provider`` field.
    """
    manifest = _write_backend_manifest(tmp_path, vad="acmevad")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    _pin_extras(monkeypatch, "acme_vad_sdk")

    planned = json.loads(cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"]).stdout)
    diagnosed = json.loads(
        cli.invoke(
            app, ["doctor", "--manifest", str(manifest), "--json", "--environment", "production"]
        ).stdout
    )

    issue = next(i for i in planned["issues"] if i["reason"] == "missing_backend")
    row = next(r for r in diagnosed["checks"] if r["name"] == "backend_vad")

    assert issue["code"] == row["code"] == "EASYCAT_E211"
    assert issue["role"] == row["role"] == "vad"
    assert issue["field"] == row["field"] == "vad:acmevad"
    assert issue["detail"] == row["detail"]
    assert issue["fix"] == row["fix"]


def test_plan_and_doctor_report_the_same_cause(
    cli: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PP-6: the headline acceptance case — one manifest, one code, two surfaces."""
    manifest = _write_manifest(tmp_path, 'stt = "deepgram"\n')
    monkeypatch.setenv("OPENAI_API_KEY", "sk-stub")
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    _pin_extras(monkeypatch)

    planned = json.loads(cli.invoke(app, ["plan", "--manifest", str(manifest), "--json"]).stdout)
    diagnosed = json.loads(
        cli.invoke(
            app, ["doctor", "--manifest", str(manifest), "--json", "--environment", "production"]
        ).stdout
    )

    issue = next(i for i in planned["issues"] if i["field"] == "DEEPGRAM_API_KEY")
    row = next(r for r in diagnosed["checks"] if r["name"] == "env_deepgram")

    assert issue["code"] == row["code"] == "EASYCAT_E203"
    assert issue["role"] == row["role"] == "stt"
    assert row["field"] == "DEEPGRAM_API_KEY"
