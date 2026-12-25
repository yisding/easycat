"""Every on/off environment variable is read by one rule."""

from __future__ import annotations

import pytest

from easycat._internal.env import is_truthy


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        (" Yes ", True),
        ("on", True),
        ("", False),
        ("0", False),
        ("false", False),
        ("off", False),
        ("2", False),
        ("ture", False),
    ],
)
def test_the_readers_of_on_off_variables_agree(
    value: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert is_truthy(value) is expected

    from easycat import VoiceApp
    from easycat.debugger import dev
    from easycat.session._resolve import resolve

    monkeypatch.setenv("EASYCAT_DEV", value)
    assert dev.dev_mode_opted_in() is expected

    environ = {"EASYCAT_EMERGENCY_EXPORT": value}
    assert resolve(VoiceApp(None), "text", environ).debug.emergency_export is expected


def test_an_unset_variable_is_off() -> None:
    assert is_truthy(None) is False
