"""Location-free source sites shared by the structural inventory ratchets.

Each inventory supplies an AST visitor that records :class:`Candidate` entries;
this module numbers repeated ones, compares them with a reviewed manifest, and
renders the drift.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True, order=True, slots=True)
class Site:
    """One structural source occurrence without a source location."""

    category: str
    path: str
    qualname: str
    construct: str
    ast_hash: str
    occurrence: int

    def as_record(self) -> str:
        return "\t".join(
            (
                self.category,
                self.path,
                self.qualname,
                self.construct,
                self.ast_hash,
                str(self.occurrence),
            )
        )

    @classmethod
    def from_record(cls, record: str) -> Site:
        category, path, qualname, construct, ast_hash, occurrence = record.split("\t")
        return cls(category, path, qualname, construct, ast_hash, int(occurrence))


@dataclass(frozen=True, slots=True)
class Finding:
    """A stable site plus an ephemeral line for failure diagnostics."""

    site: Site
    line: int


@dataclass(frozen=True, order=True, slots=True)
class Candidate:
    """One visited construct, before repeated ones are numbered."""

    category: str
    path: str
    qualname: str
    construct: str
    ast_hash: str
    line: int


class SiteVisitor(Protocol):
    candidates: list[Candidate]

    def visit(self, node: ast.AST) -> object: ...


def scan_sites(
    source_root: Path,
    make_visitor: Callable[[str], SiteVisitor],
    *,
    targets: Iterable[str] | None = None,
) -> list[Finding]:
    """Visit *targets*, or every module under *source_root*, and number the sites."""
    if targets is None:
        targets = (path.relative_to(source_root).as_posix() for path in source_root.rglob("*.py"))
    candidates: list[Candidate] = []
    for relative_path in sorted(targets):
        path = source_root / relative_path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = make_visitor(relative_path)
        visitor.visit(tree)
        candidates.extend(visitor.candidates)

    occurrences: Counter[tuple[str, ...]] = Counter()
    findings: list[Finding] = []
    for item in sorted(candidates):
        identity = (item.category, item.path, item.qualname, item.construct, item.ast_hash)
        findings.append(Finding(Site(*identity, occurrences[identity]), item.line))
        occurrences[identity] += 1
    return findings


def inventory_delta(expected: set[Site], actual: set[Site]) -> tuple[list[Site], list[Site]]:
    """Return added and removed sites in stable order."""
    return sorted(actual - expected), sorted(expected - actual)


def format_delta(
    added: list[Site],
    removed: list[Site],
    *,
    label: str,
    findings: Sequence[Finding] = (),
) -> str:
    """Render inventory drift with current line numbers when available."""
    lines = {finding.site: finding.line for finding in findings}
    sections: list[str] = []
    if added:
        sections.append(
            f"new {label} sites:\n  "
            + "\n  ".join(_format_site(site, line=lines.get(site)) for site in added)
        )
    if removed:
        sections.append(
            f"removed or structurally changed {label} sites:\n  "
            + "\n  ".join(_format_site(site) for site in removed)
        )
    return "\n".join(sections)


def _format_site(site: Site, *, line: int | None = None) -> str:
    location = f"{site.path}:{line}" if line is not None else site.path
    return (
        f"{location} [{site.category}] {site.qualname} {site.construct} "
        f"{site.ast_hash}#{site.occurrence}"
    )
