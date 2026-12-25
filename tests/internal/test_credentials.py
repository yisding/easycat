"""A value that somebody copied from an example is not a credential."""

from __future__ import annotations

import pytest

from easycat._internal.credentials import has_usable_credential, is_example_value


@pytest.mark.parametrize(
    "value",
    [
        "sk-your-key-here",
        "your-deepgram-key",
        "YOUR_API_KEY",
        "sk-...",
        "...",
        "<paste it here>",
        "changeme",
        "change-me",
        "wss://your-public-host.example/media",
    ],
)
def test_values_from_an_example(value: str) -> None:
    assert is_example_value(value)
    assert not has_usable_credential(value)


@pytest.mark.parametrize(
    "value",
    ["sk-proj-Abc123", "0123456789abcdef", "wss://voice.example.com", "yourself", "s3cr3t"],
)
def test_values_that_can_be_real(value: str) -> None:
    assert not is_example_value(value)
    assert has_usable_credential(value)


@pytest.mark.parametrize("value", [None, "", " \t"])
def test_nothing_is_not_an_example(value: str | None) -> None:
    assert not is_example_value(value or "")
    assert not has_usable_credential(value)
