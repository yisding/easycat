from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from perf import bench_journal


def test_measures_both_journals(capsys: pytest.CaptureFixture[str], monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["bench_journal.py", "--records", "5"])

    bench_journal.main()

    result = json.loads(capsys.readouterr().out)
    for journal in ("in_memory_append_us", "sqlite_append_us"):
        assert result[journal]["count"] == 5
        assert result[journal]["p50"] > 0


def test_writes_the_result_to_a_file(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "journal.json"
    monkeypatch.setattr(
        sys, "argv", ["bench_journal.py", "--records", "1", "--output", str(output)]
    )

    bench_journal.main()

    assert json.loads(output.read_text())["sqlite_append_us"]["count"] == 1
