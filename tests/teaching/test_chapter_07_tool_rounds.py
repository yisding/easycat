"""Keep Chapter 7's tool loop ending in speech, whatever the model and tools do."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import runpy
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from easycat.events import STTEvent, STTEventType, TTSEventType
from easycat.runtime import InMemoryRingBuffer
from tests.teaching import _script_runner as script_runner

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "07-tools"
PROBE = CHAPTER / "tool_timeline_probe.py"


@pytest.fixture
def chapter(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    spec = importlib.util.spec_from_file_location("teaching_07_tools", CHAPTER / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "FILLER_AFTER_S", 0.02)

    async def slow(**_kwargs) -> str:
        await asyncio.sleep(0.06)
        return "slow result"

    async def fast(**_kwargs) -> str:
        return "fast result"

    monkeypatch.setitem(module.TOOL_IMPLS, "slow", slow)
    monkeypatch.setitem(module.TOOL_IMPLS, "fast", fast)
    return module


def text(content: str):
    return SimpleNamespace(content=content, tool_calls=None)


def tool(name: str, arguments: str = "{}", index: int = 0):
    function = SimpleNamespace(name=name, arguments=arguments)
    piece = SimpleNamespace(index=index, id=f"call-{name}-{index}", function=function)
    return SimpleNamespace(content=None, tool_calls=[piece])


class ScriptedModel:
    """Replays one list of deltas per model call and keeps every request."""

    def __init__(self, *passes) -> None:
        self.passes = iter(passes)
        self.requests: list[dict] = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request):
        self.requests.append(json.loads(json.dumps(request)))
        deltas = next(self.passes)

        async def stream():
            for delta in deltas:
                yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)])

        return stream()


async def ask(chapter, model) -> tuple[list, InMemoryRingBuffer]:
    queue: asyncio.Queue = asyncio.Queue()
    journal = InMemoryRingBuffer(capacity=100)
    await chapter.run_agent_streaming(model, "question", queue, journal)
    spoken = []
    while (item := queue.get_nowait()) is not None:
        spoken.append(item)
    assert queue.empty()
    return spoken, journal


async def test_text_before_a_tool_call_is_spoken_and_remembered_in_full(chapter) -> None:
    model = ScriptedModel(
        [text("Sure, happy to help. "), text("Let me look"), tool("fast")],
        [text("Done.")],
    )

    spoken, _ = await ask(chapter, model)

    assert [item.text for item in spoken] == ["Sure, happy to help.", "Let me look", "Done."]
    history = model.requests[1]["messages"]
    assert history[2]["content"] == "Sure, happy to help. Let me look"
    assert history[3] == {
        "role": "tool",
        "tool_call_id": "call-fast-0",
        "content": "fast result",
    }


async def test_a_second_tool_round_still_ends_in_an_answer(chapter) -> None:
    model = ScriptedModel([tool("fast")], [tool("slow")], [text("All done.")])

    spoken, _ = await ask(chapter, model)

    assert spoken[-1] == chapter.Speech("All done.", llm_pass=3)


async def test_a_model_that_keeps_calling_tools_is_made_to_answer(chapter) -> None:
    rounds = [[tool("fast")] for _ in range(chapter.MAX_TOOL_ROUNDS)]
    model = ScriptedModel(*rounds, [text("Here is what I have.")])

    spoken, _ = await ask(chapter, model)

    choices = [request["tool_choice"] for request in model.requests]
    assert choices == ["auto"] * chapter.MAX_TOOL_ROUNDS + ["none"]
    assert spoken[-1].text == "Here is what I have."


@pytest.mark.parametrize(
    ("call", "error"),
    [
        (tool("broken"), "RuntimeError: api down"),
        (tool("missing"), "KeyError"),
        (tool("fast", arguments='{"city": '), "JSONDecodeError"),
        (tool("hangs"), "TimeoutError"),
    ],
    ids=("raises", "unknown", "bad-arguments", "too-slow"),
)
async def test_a_failing_tool_becomes_something_the_model_can_say(
    chapter, monkeypatch, call, error
) -> None:
    async def broken() -> str:
        raise RuntimeError("api down")

    async def hangs() -> str:
        await asyncio.Event().wait()
        return "never"

    monkeypatch.setitem(chapter.TOOL_IMPLS, "broken", broken)
    monkeypatch.setitem(chapter.TOOL_IMPLS, "hangs", hangs)
    monkeypatch.setattr(chapter, "TOOL_TIMEOUT_S", 0.05)
    model = ScriptedModel([call], [text("Sorry, I could not check that.")])

    spoken, journal = await ask(chapter, model)

    assert spoken[-1].text == "Sorry, I could not check that."
    told_to_model = model.requests[1]["messages"][-1]["content"]
    assert "did not work" in told_to_model
    assert "api down" not in told_to_model
    result = next(row.data for row in journal.read() if row.name == "tool.call.result")
    assert error in result["error"]


async def test_two_slow_tools_run_together_behind_one_filler(chapter) -> None:
    model = ScriptedModel([tool("slow"), tool("slow", index=1)], [text("Both done.")])

    spoken, journal = await ask(chapter, model)

    assert [(item.kind, item.text) for item in spoken] == [
        ("filler", chapter.FILLER),
        ("reply", "Both done."),
    ]
    assert spoken[0].tool_call_id == "call-slow-0"
    names = [row.name for row in journal.read() if row.name.startswith("tool.")]
    assert names == ["tool.call.started"] * 2 + ["tool.call.result"] * 2


async def test_no_filler_for_a_fast_tool_or_when_the_model_already_spoke(chapter) -> None:
    fast, _ = await ask(chapter, ScriptedModel([tool("fast")], [text("Done.")]))
    talking, _ = await ask(
        chapter, ScriptedModel([text("Let me look."), tool("slow")], [text("Done.")])
    )

    assert [item.kind for item in fast + talking] == ["reply"] * 3


async def test_no_filler_switch_waits_in_silence(chapter, monkeypatch) -> None:
    monkeypatch.setattr(chapter, "FILLER_AFTER_S", None)

    spoken, _ = await ask(chapter, ScriptedModel([tool("slow")], [text("Done.")]))

    assert [item.kind for item in spoken] == ["reply"]


@pytest.mark.parametrize(
    ("accepts", "first_kind"), [([True, True], "filler"), ([False, True], "reply")]
)
async def test_filler_counts_as_first_audio_but_never_as_the_answer(
    chapter, capsys, accepts, first_kind
) -> None:
    decisions = iter(accepts)

    class STT:
        async def events(self):
            yield STTEvent(type=STTEventType.FINAL, text="hello")

    class TTS:
        async def synthesize(self, _payload):
            yield SimpleNamespace(type=TTSEventType.AUDIO, audio=SimpleNamespace(duration_ms=20.0))

    class Transport:
        async def send_audio(self, _chunk) -> bool:
            return next(decisions)

    journal = InMemoryRingBuffer(capacity=100)
    model = ScriptedModel([tool("slow")], [text("Done.")])
    await chapter.run_turn(Transport(), STT(), model, TTS(), journal)

    rows = {row.name: row.data for row in journal.read()}
    gap = rows["turn.gap"]
    assert rows["tts.first_audio"]["kind"] == first_kind
    assert (gap["answer_gap_ms"] > gap["total_gap_ms"]) == (first_kind == "filler")
    assert ("answer gap" in capsys.readouterr().out) == (first_kind == "filler")


def test_blocking_tool_runs_the_chapter_without_a_filler(monkeypatch) -> None:
    ran: list[tuple[str, list[str]]] = []
    real_run_path = runpy.run_path
    monkeypatch.setattr(sys, "argv", ["blocking_tool.py"])

    def record(path: str, run_name: str) -> None:
        ran.append((Path(path).name, sys.argv[1:]))

    monkeypatch.setattr(runpy, "run_path", record)
    real_run_path(str(CHAPTER / "blocking_tool.py"), run_name="__main__")

    assert ran == [("main.py", ["--no-filler"])]


def test_timeline_probe_reports_what_the_user_hears() -> None:
    completed = script_runner.run(
        [sys.executable, str(PROBE)], cwd=ROOT, check=True, capture_output=True, text=True
    )
    rows = {row["tool_ms"]: row for row in json.loads(completed.stdout)}

    # A fast tool never reaches the filler timer, yet two model calls keep the line quiet.
    assert rows[50]["with_filler"] == rows[50]["no_filler"]
    assert rows[50]["no_filler"]["first_sound_ms"] == 1420
    # A filler moves the first sound. It never moves the answer forward.
    assert rows[1500]["no_filler"]["answer_starts_ms"] == 2870
    assert rows[1500]["with_filler"] == {
        "first_sound_ms": 1090,
        "answer_starts_ms": 2870,
        "longest_silence_ms": 1090,
    }
    # The answer is ready first here and has to wait for the filler to end.
    assert rows[500]["with_filler"]["answer_starts_ms"] == 1957
    assert rows[500]["no_filler"]["answer_starts_ms"] == 1870
    # One short line cannot cover a four second lookup.
    assert rows[4000]["with_filler"]["longest_silence_ms"] == 3413
