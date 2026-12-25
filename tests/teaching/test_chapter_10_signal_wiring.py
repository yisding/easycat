"""Keep Chapter 10's detector, stage selection and wrong version honest."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "10-cleaning-signal"


def _load(monkeypatch: pytest.MonkeyPatch, stem: str):
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=object))
    spec = importlib.util.spec_from_file_location(f"teaching_ch10_{stem}", CHAPTER / f"{stem}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


async def test_main_detector_journals_vad_decisions(monkeypatch: pytest.MonkeyPatch) -> None:
    chapter = _load(monkeypatch, "main")
    rows: list[dict] = []

    class Journal:
        def append(self, **row) -> None:
            rows.append(row)

    class ScriptedVAD:
        def __init__(self) -> None:
            self.script = iter(([chapter.VADStartSpeaking()], [], [chapter.VADStopSpeaking()]))

        async def process(self, _chunk):
            for event in next(self.script):
                yield event

    async def audio():
        for chunk in ("a", "b", "c"):
            yield chunk

    detector = chapter.MiniTurnDetector(ScriptedVAD(), Journal(), preroll_frames=0)
    events = [event async for event in detector.frames(audio())]

    assert [tag for tag, _ in events] == ["speech_started", "frame", "frame", "speech_ended"]
    last_sound_at = events[-1][1]
    assert isinstance(last_sound_at, float)
    assert [row["name"] for row in rows] == ["vad.start", "vad.stop"]
    stop_ms = rows[-1]["data"]["t_ms"]
    assert stop_ms / 1000 - last_sound_at == pytest.approx(chapter.END_SILENCE_MS / 1000, abs=0.05)


def test_disabled_stages_say_off_and_missing_ones_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """A requested stage that is not installed must not turn into a silent stand-in."""
    chapter = _load(monkeypatch, "main")
    aec, nr = chapter.create_cleaners("off", "off")
    assert aec.version_info() == nr.version_info() == {"provider": "off"}

    def missing(module: str, **_kwargs):
        raise ImportError(f"no {module}")

    monkeypatch.setattr("easycat.audio.echo_cancellation.require_module", missing)
    monkeypatch.setattr("easycat.audio.noise_reduction.require_module", missing)
    with pytest.raises(RuntimeError, match="Echo cancellation requested"):
        chapter.create_cleaners("on", "off")
    with pytest.raises(RuntimeError, match="rnnoise"):
        chapter.create_cleaners("off", "on")


async def test_wrong_order_runs_the_real_main_with_only_the_transport_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrong = _load(monkeypatch, "wrong_order")
    main = wrong.load_main()
    monkeypatch.setitem(sys.modules, main.__name__, main)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "test")
    seen: list[tuple[str, str, str]] = []

    class Stop(Exception):
        pass

    def record(aec_flag: str, nr_flag: str):
        seen.append((aec_flag, nr_flag, type(transports[-1]).__name__))
        raise Stop

    transports: list[object] = []

    def make(mode: str):
        class Offline(wrong.MODES[mode]):
            async def connect(self) -> None: ...
            async def disconnect(self) -> None: ...

        Offline.__name__ = wrong.MODES[mode].__name__

        def build(config):
            transports.append(Offline(config))
            return transports[-1]

        return build

    monkeypatch.setattr(main, "create_cleaners", record)
    monkeypatch.setattr(main, "write_bundle", lambda *_args: None)
    for mode in wrong.MODES:
        with pytest.raises(Stop):
            await main.main(aec_flag="on", nr_flag="off", transport_type=make(mode))

    assert seen == [
        ("on", "off", "EarlyReferenceTransport"),
        ("on", "off", "NoReferenceTransport"),
    ]


def test_probe_learns_the_room_and_loses_it_when_the_reference_is_early() -> None:
    from tests.teaching import _script_runner as script_runner

    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "echo_canceller_probe.py")],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stderr == ""
    result = json.loads(completed.stdout)

    def removed(case: str) -> list[int]:
        return [int(value) for value in result[case]["echo_removed_db_each_second"].split()]

    on_time = removed("reference_on_time")
    assert len(on_time) == 8
    assert on_time[0] < min(on_time[1:])  # it has to learn first
    assert min(on_time[1:]) >= 12
    assert result["reference_on_time"]["delay_it_learned_ms"] == 30

    assert min(removed("reference_20_ms_early")[1:]) >= 10
    assert result["reference_20_ms_early"]["delay_it_learned_ms"] == 50

    assert max(removed("reference_500_ms_early")) <= 6

    talking = result["echo_removed_db_while_the_user_talks_too"]
    assert talking["keeps_learning"] < 0 < talking["stops_learning"]
