"""``require_env()``: read a setting of the bot, or stop with a message that helps."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from easycat import require_env


def test_a_value_is_returned_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TWILIO_STREAM_URL", " wss://host.test/x ")

    assert require_env("TWILIO_STREAM_URL") == " wss://host.test/x "


@pytest.mark.parametrize("value", [None, "", " \t\r\n "], ids=["unset", "empty", "blank"])
@pytest.mark.parametrize(
    ("name", "code"),
    [("OPENAI_API_KEY", "EASYCAT_E203"), ("TWILIO_STREAM_URL", "EASYCAT_E210")],
)
def test_a_missing_value_stops_the_program_and_says_what_to_do(
    name: str, code: str, value: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)

    with pytest.raises(SystemExit) as excinfo:
        require_env(name)

    stopped = excinfo.value
    assert stopped.easycat_code == code  # type: ignore[attr-defined]
    assert stopped.easycat_context["var"] == name  # type: ignore[attr-defined]
    assert f"{code}:" in " ".join(getattr(stopped, "__notes__", ()))
    # Python prints SystemExit.code, so it has to be the message and not the error code.
    assert stopped.code == str(stopped)
    for hint in (
        f"{name} is required.",
        f"export {name}=...",
        "uv run easycat doctor",
        "uv run --env-file .env ...",
        "uv run easycat doctor --env-file .env",
    ):
        assert hint in str(stopped)


def test_a_program_that_lacks_a_value_prints_the_message_and_fails() -> None:
    env = {name: value for name, value in os.environ.items() if name != "OPENAI_API_KEY"}
    program = "from easycat import require_env; require_env('OPENAI_API_KEY')"

    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, env=env, check=False
    )

    assert result.returncode == 1
    assert result.stderr.startswith("OPENAI_API_KEY is required.")
