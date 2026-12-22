"""strip_markdown must keep a standalone run of emphasis delimiters literal.

CommonMark: a delimiter run with whitespace (or the start/end of the text) on
both sides is neither left- nor right-flanking, so it can neither open nor
close emphasis and renders as literal text. ``strip_markdown`` already keeps
a single run of two to four asterisks literal (``a *** b``), but:

* an asterisk run of five or more is matched by ``_BOLD_ASTERISK_RE`` as
  ``**`` + middle ``*`` + ``**``, so a star rating ``*****`` becomes ``*``;
  at a line start the leftover ``* `` is then taken as a list marker and the
  rating disappears entirely;
* an underscore run of three or four is matched by ``_ITALIC_UNDERSCORE_RE``
  (``a ___ b`` -> ``a _ b``), and five or more by ``_BOLD_UNDERSCORE_RE``;
* two short standalone runs in one text are paired by the bold passes as an
  opener and a closer (``a *** b *** c`` -> ``a * b * c``).

A reference CommonMark parser renders every input below unchanged.
"""

from __future__ import annotations

import pytest

from easycat.strip_markdown import strip_markdown

_BUG = (
    "strip_markdown's bold/italic passes treat non-flanking delimiter runs "
    "(e.g. a standalone '*****' or '___') as emphasis and drop delimiters"
)


@pytest.mark.parametrize(
    "text",
    [
        "I would give it ***** stars",
        "wow ****** wow",
        "a ******* b",
        "a ___ b",
        "a ____ b",
        "a _____ b",
        "a ________ b",
    ],
)
@pytest.mark.xfail(strict=True, reason=_BUG)
def test_standalone_delimiter_run_is_literal(text: str) -> None:
    assert strip_markdown(text) == text


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_unclosed_left_flanking_star_run_is_literal() -> None:
    # Left-flanking (space before, "!" after) but nothing can close it.
    assert strip_markdown("Rating: *****!") == "Rating: *****!"


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_star_rating_at_line_start_is_not_deleted() -> None:
    # "*****" -> bold("*") -> "* stars" -> list-marker pass -> "stars".
    assert strip_markdown("***** stars") == "***** stars"


@pytest.mark.parametrize("text", ["a *** b *** c", "a **** b **** c", "a __ b __ c"])
@pytest.mark.xfail(strict=True, reason=_BUG)
def test_two_standalone_runs_are_not_paired_as_emphasis(text: str) -> None:
    assert strip_markdown(text) == text


@pytest.mark.parametrize("text", ["a *** b", "a **** b", "x ** y", "a __ b", "2 ** 3 ** 4"])
def test_single_short_standalone_runs_are_already_literal(text: str) -> None:
    # Controls: a single run of 2-4 asterisks or 2 underscores stays literal.
    assert strip_markdown(text) == text


def test_real_emphasis_is_still_stripped() -> None:
    # Control: genuine flanking delimiters are still removed.
    assert strip_markdown("a **bold** and *it* b") == "a bold and it b"
