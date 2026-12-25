"""Color goes to a terminal, and never into a file or a pipe."""

from __future__ import annotations

from io import StringIO

import pytest

from easycat._internal.console import make_console


class _Terminal(StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _no_color_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("CI", raising=False)


@pytest.mark.parametrize("piped", ["stdout", "stderr"])
def test_each_stream_decides_for_itself(monkeypatch: pytest.MonkeyPatch, piped: str) -> None:
    streams = {name: _Terminal() for name in ("stdout", "stderr")} | {piped: StringIO()}
    for name, stream in streams.items():
        monkeypatch.setattr(f"sys.{name}", stream)

    make_console().print("[red]hot[/]")
    make_console(stderr=True).print("[red]hot[/]")

    assert {name: "\x1b[" in stream.getvalue() for name, stream in streams.items()} == {
        name: name != piped for name in streams
    }


@pytest.mark.parametrize(("variable", "value"), [("NO_COLOR", "0"), ("CI", "true")])
def test_a_setting_switches_color_off(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    """https://no-color.org: any value of NO_COLOR counts, also ``0``."""
    monkeypatch.setenv(variable, value)
    terminal = _Terminal()
    monkeypatch.setattr("sys.stdout", terminal)

    make_console().print("[red]hot[/]")

    assert terminal.getvalue() == "hot\n"
