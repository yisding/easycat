"""The teaching ladder's table and error codes must match what is in the repository."""

from __future__ import annotations

import re
from pathlib import Path

from easycat.errors import REGISTRY

REPO_ROOT = Path(__file__).resolve().parents[2]
TEACHING_DIR = REPO_ROOT / "docs" / "teaching"
CHAPTER_ROW_RE = re.compile(
    r"^\| (?P<number>\d+) \| \[`(?P<name>[^`]+)`\]\(\./(?P<link>[^)]+)/\) \|", re.MULTILINE
)


def _chapter_dirs() -> list[Path]:
    return sorted(TEACHING_DIR.glob("[0-9][0-9]-*"))


def test_teaching_ladder_index_matches_chapter_directories() -> None:
    readme = (TEACHING_DIR / "README.md").read_text(encoding="utf-8")
    rows = [match.groupdict() for match in CHAPTER_ROW_RE.finditer(readme)]
    chapters = [path.name for path in _chapter_dirs()]

    assert [row["link"] for row in rows] == chapters
    assert [row["name"] for row in rows] == chapters
    assert [int(row["number"]) for row in rows] == list(range(len(chapters)))


def test_teaching_chapters_have_reader_entrypoints() -> None:
    missing: list[str] = []

    for chapter_dir in _chapter_dirs():
        if not (chapter_dir / "README.md").exists():
            missing.append(f"{chapter_dir.name}: README.md")
        if not (chapter_dir / "EXERCISES.md").exists():
            missing.append(f"{chapter_dir.name}: EXERCISES.md")
        if not list(chapter_dir.glob("*.py")):
            missing.append(f"{chapter_dir.name}: runnable script")

    assert not missing, "Teaching chapters missing reader entrypoints: " + ", ".join(missing)


def test_teaching_docs_name_only_registered_error_codes() -> None:
    unknown = [
        f"{path.relative_to(REPO_ROOT).as_posix()}: {code}"
        for path in sorted(TEACHING_DIR.rglob("*.md"))
        for code in re.findall(r"\bEASYCAT_E\d{3}\b", path.read_text(encoding="utf-8"))
        if code not in REGISTRY
    ]

    assert not unknown
