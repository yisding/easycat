"""Splitting, cutting and checking a reply, over text that hypothesis makes up."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from easycat.session.interruption import _truncate_partial_text_to_boundary
from easycat.text.open_markdown import has_unclosed_markdown_delimiters
from easycat.text.sentences import split_at_sentence_boundaries


@given(text=st.text(max_size=200))
def test_split_at_sentence_boundaries_is_lossless(text: str) -> None:
    ready, remaining = split_at_sentence_boundaries(text)
    # The split partitions the input exactly: no text lost or duplicated.
    assert ready + remaining == text


@given(text=st.text(max_size=80), chars=st.integers(min_value=-5, max_value=120))
def test_truncate_partial_text_is_bounded_prefix(text: str, chars: int) -> None:
    out = _truncate_partial_text_to_boundary(text, chars)
    # Result is always a prefix of the input, never longer than it.
    assert text.startswith(out)
    assert len(out) <= len(text)
    if chars <= 0:
        assert out == ""
    if chars >= len(text):
        assert out == text


@given(text=st.text(max_size=120))
def test_has_unclosed_markdown_returns_bool_and_never_crashes(text: str) -> None:
    assert isinstance(has_unclosed_markdown_delimiters(text), bool)


@given(text=st.text(alphabet=st.sampled_from(list("ab `*_~[]()\\")), max_size=40))
def test_has_unclosed_markdown_stable_on_delimiter_soup(text: str) -> None:
    # Focused on delimiter characters: must still return a bool, not raise.
    assert isinstance(has_unclosed_markdown_delimiters(text), bool)
