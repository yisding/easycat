"""Regression tests for the shared env-flag truthiness helper.

All boolean opt-in env flags route their parse through
:func:`easycat._internal.env.is_truthy` so ``"0"``/``"false"``/``"no"``/``"off"`` are
consistently falsy and any other non-empty value is truthy. This asserts each
independent reader agrees with the shared helper for the canonical value set —
in particular ``EASYCAT_EMERGENCY_EXPORT``, which previously armed only on the
exact string ``"1"`` and silently ignored ``"true"``/``"yes"``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat._internal.env import data_root, is_truthy


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", False),
        ("false", False),
        ("1", True),
        ("true", True),
        ("yes", True),
    ],
)
def test_is_truthy_matches_across_flag_readers(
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


def test_data_root_is_the_folder_you_name_or_the_variable_or_easycat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("EASYCAT_DATA_DIR", raising=False)
    assert data_root() == Path(".easycat")

    monkeypatch.setenv("EASYCAT_DATA_DIR", "/recordings")
    assert data_root() == Path("/recordings")
    assert data_root("/elsewhere") == Path("/elsewhere")
