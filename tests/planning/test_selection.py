"""``easycat.planning.selection`` — the shared load/plan/coded-issue boundary."""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat.errors import EasyCatError
from easycat.planning import _resolution
from easycat.planning.provider_plan import ProviderPlan
from easycat.planning.selection import (
    build_manifest_plan,
    degraded_extra_roles,
    load_selected_profile,
    plan_issues,
    plan_selected_profile,
)
from easycat.project import parse_manifest


def _manifest(body: str, tmp_path: Path) -> Path:
    path = tmp_path / "easycat.toml"
    path.write_text(f'[project]\nname = "sel"\n\n{body}\n', encoding="utf-8")
    return path


def _absent(monkeypatch: pytest.MonkeyPatch, *modules: str) -> None:
    """Pin extras availability TOTALLY: *modules* absent, everything else present.

    Delegating the unnamed modules to the real ``find_spec`` would let another
    lane's missing optional extra add an entry to a whole-collection assertion.
    The hook is the resolver's default module probe: every role's extra and
    backend check reaches the interpreter through it.
    """
    absent = set(modules)
    monkeypatch.setattr(
        _resolution, "_default_module_available", lambda module: module not in absent
    )


def test_manifest_plan_defect_severity_is_scoped() -> None:
    """U-10: ``[server] auth`` is a warning; a profile token is blocking."""
    server_auth = parse_manifest(
        {
            "project": {"name": "sel"},
            "server": {"auth": "bearer-env:SRV_TOK"},
            "voice": {"default": {"transport": "webrtc"}},
        }
    )
    plan = build_manifest_plan(server_auth, environ={"OPENAI_API_KEY": "sk-stub"})
    (auth_defect,) = plan.defects
    assert auth_defect.code == "EASYCAT_E604"
    assert auth_defect.reason == "unset_reference"
    assert auth_defect.field == "SRV_TOK"
    assert auth_defect.severity == "warning"

    profile_token = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "twilio", "token": "bearer-env:TW_TOK"}},
        }
    )
    plan = build_manifest_plan(profile_token, environ={"OPENAI_API_KEY": "sk-stub"})
    (token_defect,) = plan.defects
    assert token_defect.code == "EASYCAT_E604"
    assert token_defect.reason == "unset_reference"
    assert token_defect.severity == "blocking"

    missing_token = parse_manifest(
        {"project": {"name": "sel"}, "voice": {"default": {"transport": "twilio"}}}
    )
    plan = build_manifest_plan(missing_token, environ={"OPENAI_API_KEY": "sk-stub"})
    (incomplete,) = plan.defects
    assert incomplete.code == "EASYCAT_E602"
    assert incomplete.reason == "incomplete_selection"
    assert incomplete.severity == "blocking"
    assert incomplete.field == "[voice.default]"


def test_a_token_on_a_non_phone_profile_is_not_a_requirement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``to_easyconfig`` only resolves ``token`` on a phone transport.

    A ``token`` on a websocket/webrtc/local profile binds nothing, so counting
    it as a required reference would report the profile blocked while
    ``create_session`` starts it happily.
    """
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "websocket", "token": "bearer-env:WS_TOK"}},
        }
    )

    _absent(monkeypatch)  # every extra present: the redness would be the token or nothing

    assert manifest.profile_requirements() == ()
    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})
    assert plan.defects == ()
    assert plan.has_blocking_errors is False


def test_blocking_errors_keep_each_defect_reason() -> None:
    """An unset reference is not an ``incomplete_selection``.

    Both defects are blocking, but collapsing them onto one reason breaks the
    documented ``incomplete_selection:[voice.<name>]`` shape and hides the
    difference between an absent reference value and a structurally incomplete
    profile.
    """
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "twilio", "token": "bearer-env:TW_TOK"}},
        }
    )

    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})

    assert "unset_reference:TW_TOK" in plan.blocking_errors()
    assert "incomplete_selection:TW_TOK" not in plan.blocking_errors()


def test_manifest_plan_drops_a_satisfied_reference() -> None:
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "server": {"auth": "bearer-env:SRV_TOK"},
            "voice": {"default": {"transport": "webrtc"}},
        }
    )

    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub", "SRV_TOK": "value"})

    assert plan.defects == ()


def test_blocking_manifest_defects_reach_blocking_errors() -> None:
    """V-1's unit half: a phone profile with no token cannot report READY."""
    manifest = parse_manifest(
        {"project": {"name": "sel"}, "voice": {"default": {"transport": "twilio"}}}
    )

    plan = build_manifest_plan(
        manifest, environ={"OPENAI_API_KEY": "sk-stub", "TWILIO_STREAM_TOKEN_SECRET": "t"}
    )

    assert plan.defects
    assert "incomplete_selection:[voice.default]" in plan.blocking_errors()
    assert plan.has_blocking_errors is True


def test_manifest_defect_issues_are_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    """U-11: every ``issues[]`` string reaching ``/plan`` goes through the redactor.

    ``SetupIssue.from_error`` structurally cannot redact (``errors.py`` is a
    stdlib-only leaf), so ``build_manifest_plan`` must. Pinned against a defect
    whose message quotes a manifest value, which is the shape a future defect
    rule would add.
    """
    from easycat.errors import EASYCAT_E602
    from easycat.project.manifest import ProjectManifest

    secret = "sk-live-secret-token-abcdef1234567890"
    manifest = parse_manifest(
        {"project": {"name": "sel"}, "voice": {"default": {"transport": "websocket"}}}
    )
    monkeypatch.setattr(
        ProjectManifest,
        "profile_defects",
        lambda _self, _profile="default": (
            EASYCAT_E602(path="easycat.toml", problem=f"token {secret!r} is literal", fix=secret),
        ),
    )

    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})

    (defect,) = plan.defects
    assert secret not in defect.detail
    assert secret not in defect.fix
    assert "[REDACTED_SECRET]" in defect.detail
    assert "[REDACTED_SECRET]" in defect.fix


def test_unset_reference_issue_keeps_the_registry_text_verbatim() -> None:
    """An ``unset_reference`` issue is catalog text, so the redactor must not touch it.

    ``redact_value``'s key/value rule matches ``TOKEN=``/``SECRET=``/``KEY=``
    case-insensitively and consumes to the next separator, so scrubbing
    ``EASYCAT_E604``'s ``export {var}=...`` fix rewrites the placeholder — and
    the closing backtick and paren — into ``[REDACTED_SECRET],``. That both
    breaks the copy-pasteable command and makes ``easycat plan`` disagree with
    ``easycat doctor`` about the identical cause. The var name here is chosen to
    match that rule; ``parse_auth_reference`` guarantees it cannot be a secret.
    """
    from easycat.errors import EASYCAT_E604

    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "twilio", "token": "bearer-env:TW_STREAM_TOKEN"}},
        }
    )

    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})

    (defect,) = plan.defects
    expected = EASYCAT_E604(reference="bearer-env:TW_STREAM_TOKEN", var="TW_STREAM_TOKEN")
    assert defect.reason == "unset_reference"
    assert defect.detail == expected.message
    assert defect.fix == expected.rendered_fix()
    assert "REDACTED" not in defect.fix
    assert "`export TW_STREAM_TOKEN=...`" in defect.fix


def test_plan_issues_attribute_gaps_to_pipeline_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _absent(monkeypatch, "aiortc", "livekit")
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "webrtc", "stt": "deepgram", "tts": "openai"}},
        }
    )

    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})
    issues = plan_issues(plan)
    by_field = {issue.field: issue for issue in issues}

    assert by_field["DEEPGRAM_API_KEY"].code == "EASYCAT_E203"
    assert by_field["DEEPGRAM_API_KEY"].role == "stt"
    assert by_field["DEEPGRAM_API_KEY"].severity == "blocking"
    assert by_field["webrtc"].code == "EASYCAT_E202"
    assert by_field["webrtc"].role == "transport"
    assert by_field["webrtc"].severity == "blocking"
    # A gracefully-degrading extra is reported, but only as a warning.
    assert by_field["aec"].severity == "warning"
    assert by_field["aec"].role == "echo_canceller"
    # Blocking issues sort ahead of warnings.
    assert [issue.severity for issue in issues] == sorted(issue.severity for issue in issues)


@pytest.mark.usefixtures("sdk_only_vad")
def test_plan_issues_code_a_backend_gap_with_no_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1155: the one blocking cause that used to report ``issues == ()``.

    ``acmevad`` needs an SDK with no PyPI package, so the backend declares no extra and no
    missing-extra check can see it. Without its own code the plan was
    ``blocked`` with an empty coded array — a red ``/health/ready`` and nothing
    naming the SDK.
    """
    _absent(monkeypatch, "acme_vad_sdk")
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {
                "default": {
                    "transport": "websocket",
                    "stt": "openai",
                    "tts": "openai",
                    "vad": "acmevad",
                }
            },
        }
    )

    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})
    issues = plan_issues(plan)

    assert plan.blocking_errors() == ("missing_backend:vad:acmevad",)
    (issue,) = issues
    assert issue.code == "EASYCAT_E211"
    assert issue.reason == "missing_backend"
    # The field is the blocking reason's own ``<role>:<provider>`` entry, so a
    # consumer can join the coded row to the reason it explains.
    assert issue.field == "vad:acmevad"
    assert issue.role == "vad"
    assert issue.severity == "blocking"
    assert "acmevad" in issue.detail
    # The whole point of a separate code: no install command for an extra the
    # backend does not have.
    assert "acmevad" in issue.fix
    assert "uv add" not in issue.fix
    assert "uv sync --extra" not in issue.fix


def test_plan_issues_still_code_an_unattributable_backend_entry() -> None:
    """The issue's own repro: a gap with no matching selection is not dropped.

    ``_finalize`` builds every entry from the decision it just made, so a plan
    from the planner always matches. A blocking reason with no coded row is the
    defect this function exists to prevent, so the entry is reported
    unattributed rather than silently skipped.
    """
    plan = ProviderPlan(
        profile="default",
        selected={},
        missing_env=(),
        missing_extras=(),
        warnings=(),
        missing_backends=("vad:acmevad",),
    )

    (issue,) = plan_issues(plan)

    assert plan.has_blocking_errors is True
    assert issue.code == "EASYCAT_E211"
    assert issue.field == "vad:acmevad"
    assert issue.role == "vad"


def test_plan_issues_dedupe_a_shared_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "websocket", "stt": "openai", "tts": "openai"}},
        }
    )

    issues = plan_issues(build_manifest_plan(manifest, environ={}))

    openai_issues = [issue for issue in issues if issue.field == "OPENAI_API_KEY"]
    assert len(openai_issues) == 1
    assert openai_issues[0].role == "stt"


def test_load_selected_profile_reports_a_missing_manifest(tmp_path: Path) -> None:
    with pytest.raises(EasyCatError) as raised:
        load_selected_profile(tmp_path / "nope.toml", profile="default")

    assert raised.value.code == "EASYCAT_E601"


def test_load_selected_profile_reports_an_unknown_profile(tmp_path: Path) -> None:
    path = _manifest('[voice.default]\ntransport = "webrtc"', tmp_path)

    with pytest.raises(EasyCatError) as raised:
        load_selected_profile(path, profile="nope")

    assert raised.value.code == "EASYCAT_E602"
    assert "available: default" in raised.value.message


def test_plan_selected_profile_maps_an_unknown_backend(tmp_path: Path) -> None:
    path = _manifest('[voice.default]\ntransport = "webrtc"\nvad = "silro"', tmp_path)
    _manifest_obj, voice_profile = load_selected_profile(path, profile="default")

    with pytest.raises(EasyCatError) as raised:
        plan_selected_profile(voice_profile, profile="default", environ={})

    assert raised.value.code == "EASYCAT_E602"
    assert raised.value.context["path"] == "[voice.default]"


def test_plan_selected_profile_passes_an_unknown_provider_through(tmp_path: Path) -> None:
    path = _manifest('[voice.default]\ntransport = "webrtc"\nstt = "opnai"', tmp_path)
    _manifest_obj, voice_profile = load_selected_profile(path, profile="default")

    with pytest.raises(EasyCatError) as raised:
        plan_selected_profile(voice_profile, profile="default", environ={})

    assert raised.value.code == "EASYCAT_E104"


def test_degraded_extra_roles_is_the_one_parser_of_the_planner_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Doctor reads these pairs through this helper, never a private copy."""
    _absent(monkeypatch, "livekit")
    manifest = parse_manifest(
        {
            "project": {"name": "sel"},
            "voice": {"default": {"transport": "webrtc"}},
        }
    )
    plan = build_manifest_plan(manifest, environ={"OPENAI_API_KEY": "sk-stub"})

    assert "echo_canceller_extra_aec_missing_degraded" in plan.warnings
    assert degraded_extra_roles(plan) == [("echo_canceller", "aec")]
