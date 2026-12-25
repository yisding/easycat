"""Keep Chapter 12's metrics honest about data coverage and judge output."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

from easycat.testing.turns import load_bundle

ROOT = Path(__file__).parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "12-evals-and-latency"


@pytest.fixture(autouse=True)
def _chapter_imports(monkeypatch) -> Iterator[None]:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    monkeypatch.syspath_prepend(str(CHAPTER))
    yield
    sys.modules.pop("latency_budget", None)


def load_script(filename: str):
    path = CHAPTER / filename
    name = f"teaching_ch12_coverage_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _turn(*texts: str, sound: bool = True) -> list[dict]:
    """The records evals.py needs from one turn, with one ``stt_final`` for each text."""
    records = [{"name": "stt_final", "data": {"text": text}} for text in texts]
    names = ["vad_stop_speaking", "agent_request_started", "agent_delta"]
    records += [{"name": name, "data": {}} for name in names + ["tts_audio"] * sound]
    for ms, record in enumerate(records):
        record["timing"] = {"mono_ns": ms * 100_000_000}
    return records


def test_coverage_errors_name_every_silent_exclusion() -> None:
    evals = load_script("evals.py")
    bundles = [Path("turn_a.bundle"), Path("turn_b.bundle")]

    evals._validate_coverage(bundles, {"turn_a.bundle": {}, "turn_b.bundle": {}})
    with pytest.raises(ValueError, match="missing labels for \\['turn_b.bundle'\\]"):
        evals._validate_coverage(bundles, {"turn_a.bundle": {}})
    with pytest.raises(ValueError, match="labels without bundles \\['turn_b.bundle'\\]"):
        evals._validate_coverage(bundles[:1], {"turn_a.bundle": {}, "turn_b.bundle": {}})

    assert evals._stats_from_records(_turn("hello"), bundle_name="turn_a.bundle") == {
        "heard": "hello",
        "parts_ms": (100.0, 100.0, 100.0),
        "wait_ms": 300.0,
        "bot_was_interrupted": False,
    }


def test_ground_truth_rejects_duplicate_and_mistyped_labels(tmp_path: Path) -> None:
    evals = load_script("evals.py")
    duplicate = tmp_path / "duplicate.csv"
    duplicate.write_text(
        "bundle,reference_transcript,had_real_barge_in\na.bundle,hello,0\na.bundle,hello,1\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate bundle 'a.bundle'"):
        evals._load_ground_truth(duplicate)

    invalid = tmp_path / "invalid.csv"
    invalid.write_text(
        "bundle,reference_transcript,had_real_barge_in\na.bundle,hello,yes\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="had_real_barge_in must be 0 or 1"):
        evals._load_ground_truth(invalid)


def test_evals_cli_fails_closed_on_incomplete_manifest(tmp_path: Path, monkeypatch) -> None:
    evals = load_script("evals.py")
    partial = tmp_path / "partial.csv"
    partial.write_text(
        "bundle,reference_transcript,had_real_barge_in\nturn_01_fast.bundle,what time is it,0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["evals.py", str(CHAPTER / "bundles"), str(partial)],
    )

    with pytest.raises(SystemExit, match="Invalid eval set: coverage mismatch"):
        evals.main()


def test_single_turn_contract_rejects_missing_and_multi_turn_metrics() -> None:
    evals = load_script("evals.py")

    with pytest.raises(ValueError, match="never reached tts_audio; .* must not vanish"):
        evals._stats_from_records(_turn("hello", sound=False), bundle_name="silent.bundle")
    with pytest.raises(ValueError, match="expected exactly one stt_final, found 2"):
        evals._stats_from_records(_turn("hello", "again"), bundle_name="multi.bundle")


def test_barge_f1_is_not_invented_without_positive_examples(capsys, monkeypatch) -> None:
    evals = load_script("evals.py")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "evals.py",
            str(CHAPTER / "bundles" / "golden"),
            str(CHAPTER / "bundles" / "golden" / "ground_truth.csv"),
        ],
    )

    evals.main()
    output = capsys.readouterr().out
    assert _matrix(output) == {"TP": 0, "FP": 0, "FN": 0, "TN": 3}
    assert "precision = n/a   recall = n/a   F1 = n/a" in output


def _matrix(output: str) -> dict[str, int]:
    rows = re.findall(r"^  (TP|FP|FN|TN)  .*?  +(\d+)\b", output, flags=re.MULTILINE)
    return {name: int(count) for name, count in rows}


def _copy_labeled_set(tmp_path: Path, labels: dict[str, str]) -> tuple[Path, Path]:
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    rows = ["bundle,reference_transcript,had_real_barge_in"]
    for name, real in labels.items():
        shutil.copy(CHAPTER / "bundles" / name, bundles / name)
        records = load_bundle(bundles / name).records()
        text = next(r["data"]["text"] for r in records if r["name"] == "stt_final")
        rows.append(f"{name},{text},{real}")
    csv_path = tmp_path / "ground_truth.csv"
    csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return bundles, csv_path


@pytest.mark.parametrize(
    ("labels", "matrix", "scores"),
    [
        (
            # Every real barge-in missed: recall is 0, precision has no predictions.
            {"turn_01_fast.bundle": "1", "turn_05_medium.bundle": "1"},
            {"TP": 0, "FP": 0, "FN": 2, "TN": 0},
            "precision = n/a   recall = 0.00   F1 = 0.00",
        ),
        (
            # Only a ghost interruption: precision is 0, recall has no positives.
            {"turn_01_fast.bundle": "0", "turn_03_ghost_interrupt.bundle": "0"},
            {"TP": 0, "FP": 1, "FN": 0, "TN": 1},
            "precision = 0.00   recall = n/a   F1 = 0.00",
        ),
    ],
)
def test_barge_f1_is_zero_when_every_positive_case_is_wrong(
    tmp_path: Path,
    capsys,
    monkeypatch,
    labels: dict[str, str],
    matrix: dict[str, int],
    scores: str,
) -> None:
    evals = load_script("evals.py")
    bundles, csv_path = _copy_labeled_set(tmp_path, labels)
    monkeypatch.setattr(sys, "argv", ["evals.py", str(bundles), str(csv_path)])

    evals.main()
    output = capsys.readouterr().out
    assert _matrix(output) == matrix
    assert scores in output


def test_labels_reject_a_mistyped_early_reply_column(tmp_path: Path) -> None:
    evals = load_script("evals.py")
    labels = tmp_path / "labels.csv"
    labels.write_text(
        "bundle,reference_transcript,had_real_barge_in,user_had_finished\na.bundle,hello,0,no\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="user_had_finished must be 0 or 1"):
        evals._load_ground_truth(labels)


@pytest.mark.parametrize(
    ("said", "heard", "marks"),
    [
        ("call me", "call me", ["", ""]),
        ("the meeting starts at three", "meeting starts at four", ["D", "", "", "", "S"]),
        ("stop", "please stop now", ["I", "", "I"]),
        ("", "hello", ["I"]),
    ],
)
def test_alignment_marks_each_kind_of_error(said: str, heard: str, marks: list[str]) -> None:
    evals = load_script("evals.py")
    rows = evals.align(said, heard)

    assert [mark for mark, _, _ in rows] == marks
    assert " ".join(word for _, word, _ in rows if word) == said
    assert " ".join(word for _, _, word in rows if word) == heard


def test_fixtures_are_one_turn_each_on_one_clock() -> None:
    bundles = sorted((CHAPTER / "bundles").rglob("*.bundle"))
    assert bundles
    for path in bundles:
        records = list(load_bundle(path).records())
        assert {r["turn_id"] for r in records} == {None, f"{path.stem}-turn"}, path
        times = [r["timing"]["mono_ns"] for r in records]
        assert times == sorted(times), path
        names = [r["name"] for r in records]
        if "interruption" in names:
            assert names.index("tts_audio") < names.index("interruption"), path
        assert names.count("agent_final") == 1, path


def test_judge_reads_the_transcript_and_not_what_was_really_said() -> None:
    judge = load_script("llm_judge.py")

    assert judge.extract_transcript(CHAPTER / "bundles" / "turn_05_medium.bundle") == (
        "User: remind me to buy silk\n"
        "Bot: Sure, I'll remind you to buy silk. When would you like the reminder?"
    )


@pytest.mark.asyncio
async def test_llm_judge_closes_client_and_validates_scores(monkeypatch) -> None:
    judge = load_script("llm_judge.py")
    events: list[str] = []
    raw = json.dumps(
        {
            "relevance": 5,
            "fluency": 4,
            "appropriate_length": 3,
            "reasoning": "clear",
        }
    )

    class Completions:
        async def create(self, **_kwargs):
            events.append("judge.request")
            message = types.SimpleNamespace(content=raw)
            return types.SimpleNamespace(choices=[types.SimpleNamespace(message=message)])

    class Client:
        def __init__(self) -> None:
            self.chat = types.SimpleNamespace(completions=Completions())

        async def __aenter__(self):
            events.append("client.open")
            return self

        async def __aexit__(self, _exc_type, _exc, _tb) -> None:
            events.append("client.close")

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setattr(judge, "AsyncOpenAI", Client)
    monkeypatch.setattr(judge, "extract_transcript", lambda _path: "User: hi\nBot: hello")

    result = await judge.judge(Path("turn.bundle"))
    assert result == json.loads(raw)
    assert events == ["client.open", "judge.request", "client.close"]


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ([], "judge returned a non-object"),
        (
            {"relevance": 0, "fluency": 4, "appropriate_length": 3, "reasoning": "x"},
            "judge returned invalid relevance score",
        ),
        (
            {"relevance": 5, "fluency": "4", "appropriate_length": 3, "reasoning": "x"},
            "judge returned invalid fluency score",
        ),
        (
            {"relevance": 5, "fluency": 4, "appropriate_length": 3},
            "judge returned invalid reasoning",
        ),
    ],
)
def test_llm_judge_rejects_invalid_json_objects(payload, error: str) -> None:
    judge = load_script("llm_judge.py")
    assert judge.parse_judgment(json.dumps(payload))["error"] == error
