"""Chapter 12 must show how much one slow turn controls a small-sample P95."""

from __future__ import annotations

import importlib.util
import shutil
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

from easycat.bundles.percentiles import LatencyPercentileStats

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "12-evals-and-latency"


@pytest.fixture
def evals(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.ModuleType]:
    monkeypatch.syspath_prepend(str(CHAPTER))
    spec = importlib.util.spec_from_file_location("teaching_ch12_p95", CHAPTER / "evals.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("latency_budget", None)


def test_the_script_uses_easycats_own_percentiles(evals: types.ModuleType) -> None:
    waits = [stats["wait_ms"] for stats in _all_stats(evals).values()]

    assert evals.LatencyPercentileStats is LatencyPercentileStats
    assert LatencyPercentileStats.from_values(waits).p95 == max(waits) == 2551.0


def _all_stats(evals: types.ModuleType) -> dict[str, dict]:
    return {
        path.stem: evals._bundle_stats(path) for path in (CHAPTER / "bundles").glob("*.bundle")
    }


def test_only_the_slowest_of_eight_turns_moves_p95(evals: types.ModuleType) -> None:
    waits = {name: stats["wait_ms"] for name, stats in _all_stats(evals).items()}
    without = {
        omitted: evals._percentile([ms for name, ms in waits.items() if name != omitted], "p95")
        for omitted in waits
    }

    assert without.pop("turn_02_slow_agent") == 1661.0
    assert set(without.values()) == {2551.0}


def test_percentiles_of_the_parts_do_not_add_up(evals: types.ModuleType) -> None:
    stats = list(_all_stats(evals).values())
    parts = zip(*(s["parts_ms"] for s in stats), strict=True)

    assert sum(evals._percentile(list(column), "p95") for column in parts) == 2941.0


def test_evals_cli_keeps_reporting_for_one_bundle(
    evals: types.ModuleType, tmp_path: Path, capsys, monkeypatch
) -> None:
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    shutil.copyfile(CHAPTER / "bundles" / "turn_01_fast.bundle", bundles / "turn_01_fast.bundle")
    ground_truth = tmp_path / "ground_truth.csv"
    ground_truth.write_text(
        "bundle,reference_transcript,had_real_barge_in\nturn_01_fast.bundle,what time is it,0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["evals.py", str(bundles), str(ground_truth)])

    evals.main()

    output = capsys.readouterr().out
    assert "P95 without" not in output
    assert "=== Words misheard" in output
    assert "=== Interruptions ===" in output
