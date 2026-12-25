"""A session id names folders and files, so only safe names pass."""

from __future__ import annotations

import pytest

from easycat._internal.session_id import validate_session_id


@pytest.mark.parametrize("session_id", ["a", "0", "session-1", "Call_2.retry", "a" * 128])
def test_a_safe_name_passes(session_id: str) -> None:
    assert validate_session_id(session_id) == session_id


@pytest.mark.parametrize(
    "session_id",
    [
        "",
        "   ",
        "contains space",
        "with\0nul",
        "new\n",
        "a" * 129,
        ".",
        "..",
        ".hidden",
        "../escape",
        "a/b",
        "a\\b",
        "caf\u00e9",
        None,
        7,
    ],
)
def test_anything_else_is_refused(session_id: object) -> None:
    with pytest.raises(ValueError, match="session_id must be 1-128"):
        validate_session_id(session_id)  # type: ignore[arg-type]
