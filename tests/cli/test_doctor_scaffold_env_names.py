"""Scaffold ``required_env`` / ``optional_env`` names must not end in a newline.

``easycat.cli.diagnose._env_checks._ENV_NAME_RE`` was anchored with ``$`` and used
with ``re.match``. Python's ``$`` also matches *before* a trailing ``\\n``, so
``_load_scaffold_requirements`` accepted ``required_env = ["OPENAI_API_KEY\\n"]``
even though it promises "an array of env-var names". ``easycat doctor`` then
checked a variable that can never be exported and reported the credential as
missing however the operator sets ``OPENAI_API_KEY``.

The rejection cases pin the fix; the controls pin well-formed names and other
malformed shapes.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat.cli.diagnose._env_checks import _load_scaffold_requirements


def _write_scaffold(tmp_path: Path, *, required: str, optional: str = "[]") -> Path:
    path = tmp_path / "pyproject.toml"
    path.write_text(
        "[tool.easycat.scaffold]\n"
        'template = "voice-agent"\n'
        f"required_env = {required}\n"
        f"optional_env = {optional}\n",
        encoding="utf-8",
    )
    return path


def test_required_env_name_with_trailing_newline_is_rejected(tmp_path: Path) -> None:
    path = _write_scaffold(tmp_path, required='["OPENAI_API_KEY\\n"]')
    with pytest.raises(ValueError, match="required_env"):
        _load_scaffold_requirements(path)


def test_optional_env_name_with_trailing_newline_is_rejected(tmp_path: Path) -> None:
    path = _write_scaffold(
        tmp_path, required='["OPENAI_API_KEY"]', optional='["DEEPGRAM_API_KEY\\n"]'
    )
    with pytest.raises(ValueError, match="optional_env"):
        _load_scaffold_requirements(path)


# ── controls (already pass) ────────────────────────────────────────────


def test_well_formed_env_names_load(tmp_path: Path) -> None:
    path = _write_scaffold(
        tmp_path, required='["OPENAI_API_KEY"]', optional='["DEEPGRAM_API_KEY"]'
    )
    requirements = _load_scaffold_requirements(path)
    assert requirements is not None
    assert requirements.required_env == ("OPENAI_API_KEY",)
    assert requirements.optional_env == ("DEEPGRAM_API_KEY",)


@pytest.mark.parametrize("name", ["OPENAI API KEY", "1OPENAI_API_KEY", "OPENAI_API_KEY\\nX"])
def test_other_malformed_env_names_are_already_rejected(tmp_path: Path, name: str) -> None:
    path = _write_scaffold(tmp_path, required=f'["{name}"]')
    with pytest.raises(ValueError, match="required_env"):
        _load_scaffold_requirements(path)
