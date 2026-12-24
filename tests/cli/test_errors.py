"""Error-code registry + factory + CLI exit-code mapping."""

from __future__ import annotations

import json
import sys

import pytest
import typer

from easycat.cli._errors import cli_command, exit_code_for
from easycat.errors import (
    EASYCAT_E101,
    EASYCAT_E104,
    EASYCAT_E201,
    EASYCAT_E202,
    EASYCAT_E205,
    EASYCAT_E501,
    REGISTRY,
    EasyCatError,
    EasyConfigError,
    all_codes,
    register,
    suggest_codes,
)


def test_config_errors_share_the_public_easycat_error_boundary() -> None:
    err = EasyConfigError("agent is required")

    assert isinstance(err, EasyCatError)
    assert isinstance(err, ValueError)
    assert err.code == "EASYCAT_E105"
    assert str(err) == "agent is required"
    assert err.rendered_fix() is not None
    assert exit_code_for(err.code) == 2


def test_every_registered_code_has_factory() -> None:
    """Every code in the registry has a headline that renders."""
    for code, entry in REGISTRY.items():
        assert entry.code == code
        assert entry.headline
        assert entry.cause
        assert entry.fix


def test_duplicate_registration_raises() -> None:
    with pytest.raises(RuntimeError, match="Duplicate"):
        register(
            "EASYCAT_E101",
            "dup",
            cause="x",
            fix="y",
        )


def test_factory_substitutes_context() -> None:
    err = EASYCAT_E101(target="/tmp/demo")
    assert isinstance(err, EasyCatError)
    assert err.code == "EASYCAT_E101"
    assert "/tmp/demo" in err.message
    assert err.context == {"target": "/tmp/demo"}


def test_factory_missing_placeholder_raises() -> None:
    # E101's template references {target!r}; calling without it should
    # raise a clear RuntimeError (caught at dev time, not at runtime).
    with pytest.raises(RuntimeError, match="headline template"):
        EASYCAT_E101()


def test_factory_unused_kwargs_are_stored_not_substituted() -> None:
    """Extra kwargs are kept in ``context`` even if the template ignores them."""
    err = EASYCAT_E104(provider="foo", available="a, b", hint=" Did you mean 'openai'?")
    assert "Did you mean" in err.message
    assert err.context["provider"] == "foo"


def test_rendered_message_carries_fix_and_explain_hint() -> None:
    """A registered error's ``str()`` includes the fix and the explain hint."""
    err = EASYCAT_E101(target="/tmp/demo")
    rendered = str(err)
    assert "EASYCAT_E101: " in rendered
    assert "Fix:" in rendered
    assert "easycat explain EASYCAT_E101" in rendered
    fix = err.rendered_fix()
    assert fix is not None
    assert "Choose a new name" in fix


def test_rendered_message_unknown_code_is_bare() -> None:
    """An unregistered code renders ``CODE: message`` with no fix/hint."""
    err = EasyCatError("EASYCAT_E999", "boom")
    rendered = str(err)
    assert rendered == "EASYCAT_E999: boom"
    assert err.rendered_fix() is None


def test_render_survives_braced_fix_missing_context() -> None:
    """A fix template with a placeholder absent from context falls back."""
    code = "EASYCAT_TEST_RENDER"
    register(code, "headline", cause="c", fix="set {missing} now")
    try:
        err = EasyCatError(code, "headline")
        rendered = str(err)
        assert "Fix: set {missing} now" in rendered
        assert "easycat explain EASYCAT_TEST_RENDER" in rendered
    finally:
        REGISTRY.pop(code, None)


def test_optional_extra_errors_show_package_and_repo_install_commands() -> None:
    missing_extra = str(EASYCAT_E202(extra="openai-agents"))
    assert "uv add 'easycat[openai-agents]'" in missing_extra
    assert "uv sync --extra openai-agents --group dev" in missing_extra

    smart_turn = str(EASYCAT_E205())
    assert "uv add 'easycat[smart-turn]'" in smart_turn
    assert "uv sync --extra smart-turn --group dev" in smart_turn

    unknown_provider = str(EASYCAT_E104(provider="depgarm", available="deepgram", hint=""))
    assert "uv add 'easycat[deepgram]'" in unknown_provider
    assert "uv sync --extra deepgram --group dev" in unknown_provider


def test_python_version_error_shows_repo_dev_sync_command() -> None:
    message = str(EASYCAT_E201(found="3.10"))

    assert "uv python install 3.12" in message
    assert "uv sync --python 3.12 --group dev" in message
    assert "uv sync --python 3.12`" not in message


def test_factory_allows_context_key_named_code() -> None:
    """E501's headline has ``{code}``; that context key must not collide."""
    err = EASYCAT_E501(code="E999")
    assert err.code == "EASYCAT_E501"
    assert err.context == {"code": "E999"}
    assert "Unknown error code 'E999'" in err.message


def test_suggest_codes_returns_close_matches() -> None:
    matches = suggest_codes("EASYCAT_E10")
    assert any(m.startswith("EASYCAT_E1") for m in matches)


def test_runtime_and_bundle_ranges_are_registered() -> None:
    """The documented E3xx (runtime) and E4xx (bundle/replay) ranges exist."""
    for code in (
        "EASYCAT_E301",
        "EASYCAT_E302",
        "EASYCAT_E303",
        "EASYCAT_E304",
        "EASYCAT_E305",
        "EASYCAT_E401",
        "EASYCAT_E402",
        "EASYCAT_E403",
    ):
        assert code in REGISTRY


def test_runtime_timeout_errors_carry_registered_codes() -> None:
    """Runtime timeouts are catchable through the public EasyCatError base."""
    from easycat.timeouts import AgentTimeoutError, STTTimeoutError, TTSTimeoutError

    errors = (
        STTTimeoutError("stt", 1.0),
        AgentTimeoutError(1.0),
        TTSTimeoutError("tts", 1.0),
    )
    assert [err.code for err in errors] == [
        "EASYCAT_E301",
        "EASYCAT_E302",
        "EASYCAT_E303",
    ]
    for err in errors:
        assert isinstance(err, EasyCatError)
        assert err.code in REGISTRY
        assert err.context["timeout"] == 1.0


def test_exit_code_mapping() -> None:
    assert exit_code_for("EASYCAT_E101") == 101
    assert exit_code_for("EASYCAT_E102") == 4
    assert exit_code_for("EASYCAT_E103") == 2
    assert exit_code_for("EASYCAT_E203") == 3
    assert exit_code_for("EASYCAT_E501") == 2
    assert exit_code_for("EASYCAT_E210") == 1
    # Unlisted codes fall back to 1.
    assert exit_code_for("EASYCAT_E999") == 1


def _raise_e404(json_output: bool = False) -> None:
    raise EasyCatError("EASYCAT_E404", "missing journal")


@pytest.mark.parametrize(
    ("decorated", "expected_command"),
    [
        pytest.param(cli_command(_raise_e404), "_raise_e404", id="bare"),
        pytest.param(cli_command("journal_follow")(_raise_e404), "journal_follow", id="named"),
    ],
)
def test_cli_command_labels_escaped_errors_with_the_envelope_name(
    capsys: pytest.CaptureFixture[str], decorated: object, expected_command: str
) -> None:
    """An explicit name wins over ``fn.__name__``; the bare form keeps the old label.

    Commands whose function name differs from their envelope name (``tail`` is
    ``follow_journal`` but emits ``journal_follow``) used to report two
    ``command`` values depending on whether the error escaped to the wrapper.
    """
    assert callable(decorated)
    assert decorated.__name__ == "_raise_e404"  # type: ignore[attr-defined]
    with pytest.raises(typer.Exit) as exc_info:
        decorated(json_output=True)

    assert exc_info.value.exit_code == 5
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == expected_command
    assert payload["code"] == "EASYCAT_E404"


def _hide_module(monkeypatch: pytest.MonkeyPatch, module: str) -> None:
    """Make the REAL ``require_module`` see *module* as not installed.

    Patches the seam ``easycat._extras.require_module`` itself consults —
    ``sys.modules`` plus ``importlib.util.find_spec`` — rather than stubbing
    ``require_module``, so the production call site's own ``extra=`` argument is
    what the assertion reads. Identical in the credential-free lane and in an
    extras lane that really has ``aiortc`` installed.
    """
    import importlib.util

    real_find_spec = importlib.util.find_spec
    monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args, **kwargs: (
            None if name == module else real_find_spec(name, *args, **kwargs)
        ),
    )


def test_missing_webrtc_extra_is_coded_where_a_browser_call_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from easycat.transports._webrtc_audio import OutboundAudioSource

    _hide_module(monkeypatch, "aiortc")
    with pytest.raises(ImportError) as raised:
        OutboundAudioSource().create_track()

    assert raised.value.code == "EASYCAT_E202"  # type: ignore[attr-defined]
    assert raised.value.context["extra"] == "webrtc"  # type: ignore[attr-defined]


def test_related_codes_link_credential_and_extra_failures() -> None:
    """``easycat explain`` routes a reader across the same failure family."""
    assert "EASYCAT_E203" in REGISTRY["EASYCAT_E202"].related
    assert "EASYCAT_E202" in REGISTRY["EASYCAT_E203"].related


def test_no_new_error_codes_were_added() -> None:
    """A new code is a deliberate act: update this list and the reference together."""
    assert set(all_codes()) == {
        "EASYCAT_E101",
        "EASYCAT_E102",
        "EASYCAT_E103",
        "EASYCAT_E104",
        "EASYCAT_E105",
        "EASYCAT_E201",
        "EASYCAT_E202",
        "EASYCAT_E203",
        "EASYCAT_E204",
        "EASYCAT_E205",
        "EASYCAT_E206",
        "EASYCAT_E207",
        "EASYCAT_E208",
        "EASYCAT_E209",
        "EASYCAT_E210",
        "EASYCAT_E301",
        "EASYCAT_E302",
        "EASYCAT_E303",
        "EASYCAT_E304",
        "EASYCAT_E305",
        "EASYCAT_E401",
        "EASYCAT_E402",
        "EASYCAT_E403",
        "EASYCAT_E404",
        "EASYCAT_E501",
    }
