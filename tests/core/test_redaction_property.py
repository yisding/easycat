"""Redaction of text made at random."""

from __future__ import annotations

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from easycat import redaction
from easycat.redaction import redact_text

# Rich in the characters that the patterns look for, such as those of "sk-", "req_",
# "https://", "bearer" and "authorization".
_LIKELY = st.text(alphabet=list("skestoyrphbnaiquXYZ0123 -_/:.@+()="), max_size=80)


@given(text=_LIKELY | st.text(max_size=200))
def test_redacting_twice_changes_nothing_more(text: str) -> None:
    once = redact_text(text)
    assert redact_text(once) == once


@pytest.mark.parametrize(
    "pattern", [pattern for pattern, _replacement in redaction._PII_TEXT_REDACTIONS]
)
@given(data=st.data())
def test_the_quick_look_finds_whatever_a_pattern_finds(
    pattern: re.Pattern[str], data: st.DataObject
) -> None:
    text = data.draw(st.from_regex(pattern, fullmatch=True))
    assert redaction._PII_TEXT_REDACTION_TRIGGER_RE.search(text) is not None
