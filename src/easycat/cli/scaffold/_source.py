"""Where a new project gets EasyCat from: PyPI, a folder on this computer, or a Git address."""

from __future__ import annotations

import importlib.metadata
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

from easycat.errors import EASYCAT_E102, EasyCatError


@dataclass(frozen=True, slots=True)
class EasyCatSource:
    """At most one of a local folder and a Git address. With neither, it is PyPI."""

    local_path: Path | None = None
    git_url: str | None = None
    git_rev: str | None = None

    def as_toml(self) -> str:
        """Return the table for ``pyproject.toml``, or nothing for PyPI."""
        if self.git_url is not None:
            fields = f"git = {json.dumps(self.git_url)}"
            if self.git_rev is not None:
                fields += f", rev = {json.dumps(self.git_rev)}"
            comment = "# Name a commit in `rev`, so that every install gets the same EasyCat."
        elif self.local_path is not None:
            fields = f"path = {json.dumps(str(self.local_path))}, editable = true"
            comment = (
                "# EasyCat is not on PyPI yet, so it comes from this folder.\n"
                "# Delete this table once it is, and run `uv sync` again."
            )
        else:
            return ""
        return f"\n{comment}\n[tool.uv.sources]\neasycat = {{ {fields} }}"


def easycat_requirement(extras: tuple[str, ...]) -> str:
    """Return the dependency on this version of EasyCat or a later one."""
    # A local label, as in 0.1.0+local, is not allowed after ">=".
    version = importlib.metadata.version("easycat").partition("+")[0]
    return f"easycat[{','.join(extras)}]>={version}"


def choose_source(path: str | None, git_url: str | None, git_rev: str | None) -> EasyCatSource:
    """Check the source that the user named, or find the checkout this command runs from."""
    if path is not None and (git_url is not None or git_rev is not None):
        raise EASYCAT_E102(
            problem="a local EasyCat and a Git address are mutually exclusive. Pass either "
            "--easycat-source, or --easycat-git with an optional --easycat-git-rev"
        )
    if git_url is not None:
        _check_git_url(git_url)
        _check_git_revision(git_rev)
        return EasyCatSource(git_url=git_url, git_rev=git_rev)
    if git_rev is not None:
        raise _invalid_git_source(
            "a revision requires --easycat-git or the easycat_git config field"
        )
    if path is not None:
        return EasyCatSource(local_path=_checkout(path))
    return EasyCatSource(local_path=editable_checkout())


def _checkout(path: str) -> Path:
    if not path.strip():
        raise EASYCAT_E102(problem="easycat_source must be a non-empty checkout path")
    checkout = Path(path).expanduser().resolve()
    if not (checkout / "pyproject.toml").is_file():
        raise EASYCAT_E102(
            problem=f"easycat_source {path!r} is not an EasyCat checkout "
            "(no pyproject.toml found there). Point it at the repository root, "
            "e.g. --easycat-source ~/Code/easycat."
        )
    return checkout


def editable_checkout() -> Path | None:
    """Return the checkout that this EasyCat is an editable install of, if it is one.

    ``direct_url.json`` (PEP 610) names it. Until EasyCat is on PyPI, a project that is
    made from a checkout can only be installed from there.
    """
    try:
        raw = importlib.metadata.distribution("easycat").read_text("direct_url.json")
        data = json.loads(raw or "{}")
    except (importlib.metadata.PackageNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("dir_info", {}).get("editable"):
        return None
    url = data.get("url")
    if not isinstance(url, str) or not url.startswith("file://"):
        return None
    checkout = Path(unquote(urlsplit(url).path))
    return checkout if (checkout / "pyproject.toml").is_file() else None


def _invalid_git_source(problem: str) -> EasyCatError:
    return EASYCAT_E102(problem=f"invalid easycat Git source: {problem}")


def _check_git_url(url: str) -> None:
    """Refuse what uv cannot fetch, and a password, which would end up in the project's files."""
    if not url or any(char.isspace() for char in url):
        raise _invalid_git_source("URL must be a non-empty string without whitespace")
    parsed = urlsplit(url)
    if parsed.query or parsed.fragment:
        raise _invalid_git_source("URLs must not include query strings or fragments")
    is_ssh_address = re.fullmatch(r"[^/@:\s]+@[^/@:\s]+:[^\s]+", url)  # git@github.com:org/repo
    if not parsed.scheme and is_ssh_address:
        return
    if parsed.scheme not in {"git", "http", "https", "ssh"}:
        raise _invalid_git_source(
            "URL must use git://, http://, https://, ssh://, or Git's user@host:path form"
        )
    if not parsed.hostname or not parsed.path.strip("/"):
        raise _invalid_git_source("URL must include a host and repository path")
    if parsed.scheme in {"http", "https"} and (parsed.username or parsed.password):
        raise _invalid_git_source(
            "HTTP(S) URLs must not embed credentials; use a Git credential helper"
        )
    if parsed.password:
        raise _invalid_git_source("URLs must not embed passwords or tokens")


def _check_git_revision(revision: str | None) -> None:
    if revision is None:
        return
    if not revision or any(char.isspace() for char in revision):
        raise _invalid_git_source("revision must be non-empty and contain no whitespace")
    if revision.startswith("-"):
        raise _invalid_git_source("revision must not start with '-'")
