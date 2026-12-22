"""strip_markdown must not rewrite URLs written as autolinks or bare URLs.

gh 1209 fixed ``[label](url)`` links by stashing the rendered destination
behind a sentinel before the emphasis passes, so ``/_next_/`` keeps its
underscores. The same URL written as a CommonMark autolink
(``<https://...>``) or as a bare URL is not stashed, so the bold, italic and
strikethrough passes rewrite it:

* ``<https://example.com/_next_/static>`` -> ``.../next/static``
* ``https://github.com/o/r/blob/main/__init__.py`` -> ``.../init.py``

CommonMark gives autolinks the same precedence as code spans: their content
is literal and emphasis is never parsed inside them. Bare URLs are literal
under GFM's extended-autolink rule (plain CommonMark would parse emphasis
there), which is what LLM output follows. Either way the URL that reaches
TTS (and the transcript) is a different, usually broken, address.

The assertions check only that the URL text survives unchanged, so they hold
whether a fix keeps or removes the autolink's angle brackets.
"""

from __future__ import annotations

import pytest

from easycat.strip_markdown import strip_markdown

_BUG = (
    "strip_markdown only protects [label](url) destinations; URLs in <autolinks> "
    "and bare URLs go through the emphasis passes and lose _ / __ / * / ~~"
)

_URLS = [
    "https://example.com/_next_/static",
    "https://github.com/o/r/blob/main/src/__init__.py",
    "https://example.com/*draft*/page",
    "https://example.com/~~old~~/page",
]


@pytest.mark.parametrize("url", _URLS)
@pytest.mark.xfail(strict=True, reason=_BUG)
def test_autolink_url_is_not_rewritten(url: str) -> None:
    result = strip_markdown(f"See <{url}> for details.")

    assert url in result


@pytest.mark.parametrize("url", _URLS)
@pytest.mark.xfail(strict=True, reason=_BUG)
def test_bare_url_is_not_rewritten(url: str) -> None:
    result = strip_markdown(f"See {url} for details.")

    assert url in result


@pytest.mark.parametrize("url", _URLS)
def test_inline_link_destination_is_already_protected(url: str) -> None:
    # Control (gh 1209): the same URL as a [label](url) destination survives.
    assert strip_markdown(f"See [docs]({url}) for details.") == f"See docs {url} for details."


def test_emphasis_outside_the_url_is_still_stripped() -> None:
    # Control: ordinary emphasis next to an autolink is still removed.
    result = strip_markdown("Read **this**: <https://example.com/docs>")

    assert result.startswith("Read this:")
    assert "https://example.com/docs" in result
    assert "**" not in result
