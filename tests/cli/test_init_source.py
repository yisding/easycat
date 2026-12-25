"""Where the project of ``easycat init`` gets EasyCat from."""

from __future__ import annotations

import json
import tomllib
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from easycat.cli._app import app
from easycat.cli.scaffold import _source, init
from easycat.cli.scaffold._source import EasyCatSource, choose_source, editable_checkout
from easycat.errors import EasyCatError

_URL = "https://github.com/yisding/easycat.git"


def _uv_source(source: EasyCatSource) -> dict[str, Any]:
    return tomllib.loads(source.as_toml())["tool"]["uv"]["sources"]["easycat"]


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    folder = tmp_path / "[work] easycat"
    folder.mkdir()
    (folder / "pyproject.toml").touch()
    return folder


def test_a_folder_is_used_as_it_is(checkout: Path) -> None:
    source = choose_source(str(checkout), None, None)

    assert _uv_source(source) == {"path": str(checkout), "editable": True}


@pytest.mark.parametrize("rev", [None, "v0.1.0", "feature/new-voice"])
@pytest.mark.parametrize(
    "url", [_URL, "git@github.com:yisding/easycat.git", "ssh://git@github.com/yisding/easycat"]
)
def test_a_git_address_works_on_every_machine(url: str, rev: str | None) -> None:
    source = choose_source(None, url, rev)

    assert _uv_source(source) == {"git": url} | ({"rev": rev} if rev else {})


def _installed_as(monkeypatch: pytest.MonkeyPatch, direct_url: dict[str, Any] | None) -> None:
    text = None if direct_url is None else json.dumps(direct_url)
    distribution = SimpleNamespace(read_text=lambda _name: text)
    monkeypatch.setattr(_source.importlib.metadata, "distribution", lambda _name: distribution)


def test_a_project_made_from_a_checkout_uses_it(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed_as(monkeypatch, {"url": checkout.as_uri(), "dir_info": {"editable": True}})

    assert _uv_source(choose_source(None, None, None))["path"] == str(checkout)


@pytest.mark.parametrize(
    "direct_url",
    [
        None,
        {"url": "file:///a/wheel.whl", "archive_info": {}},
        {"url": "file:///no/such/checkout", "dir_info": {"editable": True}},
        {"url": "https://example.com/easycat", "dir_info": {"editable": True}},
    ],
)
def test_an_installed_easycat_comes_from_pypi(
    direct_url: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _installed_as(monkeypatch, direct_url)

    assert editable_checkout() is None
    assert EasyCatSource().as_toml() == ""


def test_an_easycat_that_is_not_installed_has_no_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    def distribution(name: str) -> None:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(_source.importlib.metadata, "distribution", distribution)

    assert editable_checkout() is None


def test_the_version_of_a_local_build_is_a_valid_lower_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_source.importlib.metadata, "version", lambda _name: "0.1.0+local")

    assert _source.easycat_requirement(("local", "aec")) == "easycat[local,aec]>=0.1.0"


@pytest.mark.parametrize(
    ("path", "url", "rev", "problem"),
    [
        ("/tmp", _URL, None, "mutually exclusive"),
        ("/tmp", None, "main", "mutually exclusive"),
        ("/no/such/folder", None, None, "not an EasyCat checkout"),
        (" ", None, None, "non-empty checkout path"),
        (None, None, "main", "revision requires --easycat-git"),
        (None, _URL, "", "revision must be non-empty"),
        (None, _URL, "--upload-pack=x", "must not start with '-'"),
        (None, "", None, "without whitespace"),
        (None, "../easycat", None, "URL must use"),
        (None, "file:///home/me/easycat", None, "URL must use"),
        (None, "https://github.com", None, "host and repository path"),
        (None, f"{_URL} repo.git", None, "without whitespace"),
        (None, "https://token@example.com/easycat.git", None, "must not embed credentials"),
        (None, "ssh://git:token@example.com/easycat.git", None, "must not embed passwords"),
        (None, f"{_URL}?access_token=secret", None, "query strings or fragments"),
        (None, f"{_URL}#access_token=secret", None, "query strings or fragments"),
        (None, "git@github.com:yisding/easycat.git?token=secret", None, "query strings"),
    ],
)
def test_a_source_that_cannot_work_is_refused(
    path: str | None, url: str | None, rev: str | None, problem: str
) -> None:
    with pytest.raises(EasyCatError, match=problem):
        choose_source(path, url, rev)


@pytest.fixture
def chosen(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str | None, ...]]:
    """Record what ``init`` asks for."""
    calls: list[tuple[str | None, ...]] = []

    def record(*args: str | None) -> EasyCatSource:
        calls.append(args)
        return EasyCatSource()

    monkeypatch.setattr(init, "choose_source", record)
    monkeypatch.chdir(tmp_path)
    return calls


_GIT = {"easycat_git": "a", "easycat_git_rev": "1"}


@pytest.mark.parametrize(
    ("config", "flags", "expected"),
    [
        ({}, [], (None, None, None)),
        ({"easycat_source": "a"}, [], ("a", None, None)),
        ({"easycat_source": "a"}, ["--easycat-source", "b"], ("b", None, None)),
        ({"easycat_git": "a", "easycat_git_rev": "1"}, [], (None, "a", "1")),
        (
            {"easycat_git": "a", "easycat_git_rev": "1"},
            ["--easycat-git-rev", "2"],
            (None, "a", "2"),
        ),
        # The revision of one repository means nothing in another.
        ({"easycat_git": "a", "easycat_git_rev": "1"}, ["--easycat-git", "b"], (None, "b", None)),
    ],
)
def test_an_option_wins_over_the_config(
    cli: CliRunner,
    chosen: list[tuple[str | None, ...]],
    config: dict[str, str],
    flags: list[str],
    expected: tuple[str | None, ...],
) -> None:
    raw = json.dumps({"schema_version": 1, "template": "text-chat", **config})

    result = cli.invoke(app, ["init", "demo", "--no-git", "--config", raw, *flags])

    assert result.exit_code == 0, result.stderr
    assert chosen == [expected]


def test_the_report_names_the_source(
    cli: CliRunner, checkout: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    command = ["init", "--template", "text-chat", "--no-git"]
    git = ["--easycat-git", _URL, "--easycat-git-rev", "feature/[beta]"]

    folder_text = cli.invoke(app, [*command, "one", "--easycat-source", str(checkout)])
    git_text = cli.invoke(app, [*command, "two", *git])
    git_json = json.loads(cli.invoke(app, [*command, "three", *git, "--json"]).stdout)

    assert f"It uses the EasyCat in {checkout}\n" in folder_text.stderr
    assert f"It uses the EasyCat in {_URL} at feature/[beta]\n" in git_text.stderr
    assert (git_json["easycat_git"], git_json["easycat_git_rev"]) == (_URL, "feature/[beta]")
