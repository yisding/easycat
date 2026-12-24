"""A run that crashes must still leave its journal behind, whatever the directory."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from easycat.debug.testing import load_bundle

ROOT = Path(__file__).resolve().parents[2]
TEACHING = ROOT / "docs" / "teaching"


class BrokenTransport:
    def __init__(self, _config) -> None:
        pass

    async def connect(self) -> None:
        raise RuntimeError("no microphone")

    async def disconnect(self) -> None:
        pass


@pytest.mark.parametrize(
    "script",
    [
        "03-parrot-naive/main.py",
        "04-vad-preroll/main.py",
        "04-vad-preroll/naive_threshold.py",
        "05-blocking-agent/main.py",
    ],
)
async def test_failed_run_still_writes_a_bundle(
    script: str, monkeypatch, tmp_path: Path, capsys
) -> None:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location("teaching_failed_run", TEACHING / script)
    assert spec is not None and spec.loader is not None
    chapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chapter)

    monkeypatch.setattr(chapter, "LocalTransport", BrokenTransport)
    if hasattr(chapter, "create_stt_provider"):
        monkeypatch.setattr(chapter, "create_stt_provider", lambda _config: object())
    monkeypatch.setattr(chapter, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(sys, "argv", [script])
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    monkeypatch.chdir(tmp_path)  # outside the repository, where a relative path used to fail

    with pytest.raises(RuntimeError, match="no microphone"):
        await chapter.main()

    (bundle,) = (tmp_path / "runs").glob("*.bundle")
    assert list(load_bundle(bundle).records()) == []
    assert f"Wrote bundle → {bundle}" in capsys.readouterr().out


async def test_blocking_agent_closes_its_long_lived_providers(monkeypatch, tmp_path: Path) -> None:
    closed: list[str] = []

    class Closable:
        def __init__(self, name: str) -> None:
            self.name = name

        async def close(self) -> None:
            closed.append(self.name)

    class QuietTransport(BrokenTransport):
        async def connect(self) -> None:
            pass

        def receive_audio(self):
            return object()

        async def disconnect(self) -> None:
            closed.append("transport")

    monkeypatch.setitem(
        sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=lambda: Closable("llm"))
    )
    spec = importlib.util.spec_from_file_location(
        "teaching_ch05_shutdown", TEACHING / "05-blocking-agent" / "main.py"
    )
    assert spec is not None and spec.loader is not None
    chapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chapter)

    async def failing_turns(*_args) -> None:
        raise RuntimeError("the model is unavailable")

    monkeypatch.setattr(chapter, "LocalTransport", QuietTransport)
    monkeypatch.setattr(chapter, "create_vad", lambda _config: Closable("vad"))
    monkeypatch.setattr(chapter, "create_tts_provider", lambda _config: Closable("tts"))
    monkeypatch.setattr(chapter, "collect_turns", failing_turns)
    monkeypatch.setattr(chapter, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")

    with pytest.raises(RuntimeError, match="the model is unavailable"):
        await chapter.main()

    assert closed == ["tts", "llm", "vad", "transport"]
    assert len(list((tmp_path / "runs").glob("*.bundle"))) == 1
