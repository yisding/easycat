"""Addresses of pages on the documentation site."""

from __future__ import annotations

SITE = "https://yisding.github.io/easycat/"


def docs_page(path: str) -> str:
    """Return where the site shows ``docs/<path>``. An installed EasyCat has no docs folder."""
    return (SITE + path.removesuffix("README.md").removesuffix(".md")).rstrip("/") + "/"
