"""Every ``EASYCAT_Exxx`` says what happened and what to do, wherever it is raised."""

from __future__ import annotations

import importlib.util
import sys

import pytest

from easycat.errors import (
    EASYCAT_E101,
    EASYCAT_E201,
    EASYCAT_E501,
    REGISTRY,
    EasyCatError,
    EasyConfigError,
    register,
    suggest_codes,
)
from easycat.timeouts import AgentTimeoutError, STTTimeoutError, TTSTimeoutError


def test_an_error_prints_its_fix_and_where_to_read_more() -> None:
    error = EASYCAT_E101(target="/tmp/demo")

    assert (error.code, error.context) == ("EASYCAT_E101", {"target": "/tmp/demo"})
    assert "/tmp/demo" in error.message
    assert str(error) == (
        f"EASYCAT_E101: {error.message}\n"
        f"  Fix: {error.rendered_fix()}\n"
        "  Run `easycat explain EASYCAT_E101` for details."
    )


def test_a_wrong_setting_is_an_easycat_error_and_a_value_error() -> None:
    error = EasyConfigError("agent is required")

    assert isinstance(error, EasyCatError)
    assert isinstance(error, ValueError)
    assert (error.code, str(error)) == ("EASYCAT_E105", "agent is required")
    assert error.rendered_fix()


def test_an_error_without_an_entry_prints_no_fix() -> None:
    error = EasyCatError("EASYCAT_E999", "boom")

    assert str(error) == "EASYCAT_E999: boom"
    assert error.rendered_fix() is None


def test_a_code_is_registered_once() -> None:
    with pytest.raises(RuntimeError, match="Duplicate"):
        register("EASYCAT_E101", "again", cause="x", fix="y")


def test_a_forgotten_value_is_noticed_where_the_error_is_made() -> None:
    with pytest.raises(RuntimeError, match="headline template"):
        EASYCAT_E101()


def test_a_fix_whose_value_is_missing_is_printed_as_it_is() -> None:
    code = "EASYCAT_TEST"
    register(code, "headline", cause="c", fix="set {missing} now")
    try:
        assert "Fix: set {missing} now" in str(EasyCatError(code, "headline"))
    finally:
        del REGISTRY[code]


def test_a_value_can_be_called_code() -> None:
    error = EASYCAT_E501(code="E999", hint="")

    assert error.code == "EASYCAT_E501"
    assert error.context["code"] == "E999"
    assert "'E999'" in error.message


def test_every_entry_is_complete_and_related_codes_exist() -> None:
    for code, entry in REGISTRY.items():
        assert entry.code == code
        assert all((entry.headline, entry.cause, entry.fix)), code
        assert [other for other in entry.related if other not in REGISTRY] == [], code


@pytest.mark.parametrize(
    ("code", "commands"),
    [
        ("E202", ["uv add 'easycat[openai-agents]'", "uv sync --extra openai-agents --group dev"]),
        ("E205", ["uv add 'easycat[smart-turn]'", "uv sync --extra smart-turn --group dev"]),
    ],
)
def test_a_missing_package_has_a_command_for_a_project_and_for_a_checkout(
    code: str, commands: list[str]
) -> None:
    fix = REGISTRY[f"EASYCAT_{code}"].fix.format(extra="openai-agents")

    assert [command for command in commands if command not in fix] == []


def test_the_fix_for_an_old_python_works_in_a_checkout() -> None:
    assert "uv sync --python 3.12 --group dev" in str(EASYCAT_E201(found="3.10"))


def test_a_code_with_a_typo_gets_suggestions() -> None:
    assert suggest_codes("EASYCAT_E1O1")[0] == "EASYCAT_E101"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (STTTimeoutError("stt", 1.0), "EASYCAT_E301"),
        (AgentTimeoutError(1.0), "EASYCAT_E302"),
        (TTSTimeoutError("tts", 1.0), "EASYCAT_E303"),
    ],
    ids=["stt", "agent", "tts"],
)
def test_a_timeout_has_a_code(error: EasyCatError, code: str) -> None:
    assert isinstance(error, EasyCatError)
    assert (error.code, error.context["timeout"]) == (code, 1.0)


def test_a_missing_webrtc_package_has_a_code(monkeypatch: pytest.MonkeyPatch) -> None:
    from easycat.transports._webrtc_audio import OutboundAudioSource

    find_spec = importlib.util.find_spec
    monkeypatch.delitem(sys.modules, "aiortc", raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args: None if name == "aiortc" else find_spec(name, *args),
    )

    with pytest.raises(ImportError) as raised:
        OutboundAudioSource().create_track()

    assert raised.value.code == "EASYCAT_E202"
    assert raised.value.context["extra"] == "browser"
