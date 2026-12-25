"""Messages go to stderr as they are, whatever is in them."""

from __future__ import annotations

from io import StringIO

import pytest
from rich.console import Console

from easycat.cli import _output


@pytest.fixture
def printed(monkeypatch: pytest.MonkeyPatch) -> StringIO:
    stream = StringIO()
    console = Console(file=stream, force_terminal=False, no_color=True, width=40)
    monkeypatch.setattr(_output, "stderr_console", console)
    return stream


@pytest.mark.parametrize("say", [_output.info, _output.success, _output.warn, _output.error])
def test_square_brackets_are_not_markup_and_lines_are_not_cut(say, printed: StringIO) -> None:
    message = "install easycat[openai-agents] in demo[red], [/] and not in demo[blue]"

    say(message)

    assert message in printed.getvalue()


def test_an_error_with_a_code_says_how_to_fix_it(printed: StringIO) -> None:
    _output.error("No SDK", code="EASYCAT_E202", fix="uv add 'easycat[openai-agents]'")

    assert "EASYCAT_E202: No SDK" in printed.getvalue()
    assert "Fix: uv add 'easycat[openai-agents]'" in printed.getvalue()
    assert "easycat explain E202" in printed.getvalue()
