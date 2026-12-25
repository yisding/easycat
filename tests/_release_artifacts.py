from __future__ import annotations

from pathlib import Path

FORBIDDEN_RELEASE_ARTIFACT_PARTS = frozenset(
    {
        ".easycat",
        ".coverage",
        ".agents",
        ".claude",
        ".codex",
        ".git",
        ".github",
        ".hypothesis",
        ".mypy_cache",
        ".pipecat-bench",
        ".pytest_cache",
        ".ruff_cache",
        ".uv-cache",
        ".venv",
        "__pycache__",
        "build",
        "coverage.xml",
        "dist",
        "docs",
        "htmlcov",
        "plan",
        "runs",
        "site",
        "tests",
    }
)
FORBIDDEN_RELEASE_ARTIFACT_SUFFIXES = (".key", ".pem", ".pyc", ".pyo")

SCAFFOLD_TEMPLATE_PATH_MARKER = "cli/scaffold/templates/"


def release_artifact_offenders(members: list[str], *, scaffold_project: bool = False) -> list[str]:
    offenders = []
    for member in members:
        parts = set(Path(member).parts)
        forbidden = set(parts & FORBIDDEN_RELEASE_ARTIFACT_PARTS)
        if "tests" in forbidden and (
            scaffold_project or SCAFFOLD_TEMPLATE_PATH_MARKER in Path(member).as_posix()
        ):
            forbidden.discard("tests")
        if (
            forbidden
            or member.endswith(FORBIDDEN_RELEASE_ARTIFACT_SUFFIXES)
            or any(part.endswith(".egg-info") for part in parts)
        ):
            offenders.append(member)
    return offenders
