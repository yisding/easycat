"""``require_env`` must reject whitespace-only values like ``easycat doctor`` does.

``easycat doctor`` and ``EasyConfig`` both treat a blank or whitespace-only
credential as missing (``easycat._credentials.has_usable_credential``).
``require_env`` only checks ``not value``, so a whitespace-only value passes
the startup guard that scaffolded apps and examples rely on. For
``OPENAI_API_KEY`` the user gets a later ``EasyConfig`` EASYCAT_E203 traceback
instead of the clean exit hint; for project variables such as
``TWILIO_STREAM_URL`` nothing downstream re-checks, so the blank value reaches
TwiML or webhook signature validation.
"""

from __future__ import annotations

import pytest

from easycat._credentials import has_usable_credential
from easycat.cli.diagnose.doctor import _env_value_state
from easycat.helpers import require_env

_BLANK_VALUES = [" ", "   ", "\t", "\n", " \t\r\n "]


@pytest.mark.xfail(
    strict=True,
    reason="require_env accepts whitespace-only values that doctor reports as missing",
)
@pytest.mark.parametrize("value", _BLANK_VALUES, ids=repr)
def test_require_env_rejects_whitespace_only_credential(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", value)

    with pytest.raises(SystemExit) as exc_info:
        require_env("OPENAI_API_KEY")

    assert exc_info.value.easycat_code == "EASYCAT_E203"  # type: ignore[attr-defined]


@pytest.mark.xfail(
    strict=True,
    reason="require_env accepts whitespace-only values that doctor reports as missing",
)
@pytest.mark.parametrize("value", _BLANK_VALUES, ids=repr)
def test_require_env_rejects_whitespace_only_project_variable(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TWILIO_STREAM_URL", value)

    with pytest.raises(SystemExit) as exc_info:
        require_env("TWILIO_STREAM_URL")

    assert exc_info.value.easycat_code == "EASYCAT_E210"  # type: ignore[attr-defined]


@pytest.mark.parametrize("value", _BLANK_VALUES, ids=repr)
def test_doctor_and_easyconfig_treat_whitespace_only_as_missing(value: str) -> None:
    """Control: the rest of EasyCat already treats these values as missing."""
    assert not has_usable_credential(value)
    assert _env_value_state(value) == "missing"


def test_require_env_rejects_empty_value(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: an empty value already exits with EASYCAT_E203."""
    monkeypatch.setenv("OPENAI_API_KEY", "")

    with pytest.raises(SystemExit) as exc_info:
        require_env("OPENAI_API_KEY")

    assert exc_info.value.easycat_code == "EASYCAT_E203"  # type: ignore[attr-defined]


def test_require_env_returns_usable_value_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: a real value is returned verbatim."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-value")

    assert require_env("OPENAI_API_KEY") == "sk-test-value"
