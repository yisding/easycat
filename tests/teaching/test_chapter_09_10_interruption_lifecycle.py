"""Keep interruption turn continuity and ownership executable."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
TEACHING = ROOT / "docs" / "teaching"
CHAPTER_9 = TEACHING / "09-interruption"
CANCEL_SCRIPTS = [
    CHAPTER_9 / "cancel.py",
    CHAPTER_9 / "estimate.py",
    TEACHING / "10-cleaning-signal" / "main.py",
]
ALL_SCRIPTS = [CHAPTER_9 / "ignore.py", *CANCEL_SCRIPTS]


def script_id(path: Path) -> str:
    return f"{path.parent.name}-{path.stem}"


@pytest.fixture(autouse=True)
def _stub_optional_openai(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(AsyncOpenAI=object))


def load_script(path: Path):
    module_name = f"teaching_lifecycle_{path.parent.name}_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class FakeJournal:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    @property
    def names(self) -> list[str]:
        return [row["name"] for row in self.rows]

    def data(self, name: str) -> dict:
        return next(row["data"] for row in self.rows if row["name"] == name)

    def append(self, **row) -> None:
        self.rows.append(row)


class FakeTransport:
    def __init__(self, pending_ms: float = 0.0) -> None:
        self.clear_calls = 0
        self.pending_ms = pending_ms

    def pending_playout_ms(self) -> float:
        return self.pending_ms

    async def clear_audio(self) -> None:
        self.clear_calls += 1
        self.pending_ms = 0.0


class FakeSTT:
    def __init__(self, final_text: str, final_type) -> None:
        self.final_text = final_text
        self.final_type = final_type
        self.calls: list[str] = []
        self.started = asyncio.Event()

    async def start_stream(self) -> None:
        self.calls.append("start")
        self.started.set()

    async def send_audio(self, chunk) -> None:
        self.calls.append(f"audio:{chunk}")

    async def end_stream(self) -> None:
        self.calls.append("end")

    async def events(self):
        yield types.SimpleNamespace(type=self.final_type, text=self.final_text)

    async def close(self) -> None:
        self.calls.append("close")


def make_reply(module, task: asyncio.Task):
    extra = (module.TurnLedger(),) if hasattr(module, "TurnLedger") else ()
    return module.Reply(task, module.CancelToken(), *extra)


async def route(module, tag: str, reply, transport, journal, history: list | None = None):
    extra = ([] if history is None else history,) if hasattr(module, "TurnLedger") else ()
    return await module.route_barge_in(tag, reply, transport, journal, *extra)


def start_coordinator(module, queue, stts, transport, journal) -> asyncio.Task:
    iterator = iter(stts)
    return asyncio.create_task(
        module.coordinator(queue, lambda: next(iterator), None, None, transport, journal)
    )


async def user_says(queue: asyncio.Queue, frame: str) -> None:
    for event in (("speech_started", None), ("frame", frame), ("speech_ended", None)):
        await queue.put(event)


async def stop(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("path", CANCEL_SCRIPTS, ids=script_id)
async def test_completed_bot_does_not_consume_next_speech_start(path: Path) -> None:
    module = load_script(path)
    journal = FakeJournal()
    transport = FakeTransport()
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished

    reply, consumed = await route(
        module, "speech_started", make_reply(module, finished), transport, journal
    )

    assert reply is None
    assert consumed is False
    assert transport.clear_calls == 0
    assert "interruption.start" not in journal.names


async def test_ignore_router_does_not_drop_event_after_bot_finishes() -> None:
    module = load_script(CHAPTER_9 / "ignore.py")
    journal = FakeJournal()
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished

    reply, consumed = await module.route_ignored_event("speech_started", finished, journal)
    assert reply is None
    assert consumed is False
    assert "user.barge_in.ignored" not in journal.names


async def test_ignore_router_swallows_and_records_speech_during_a_reply(capsys) -> None:
    module = load_script(CHAPTER_9 / "ignore.py")
    journal = FakeJournal()
    running = asyncio.create_task(asyncio.sleep(10))

    for tag in ("speech_started", "frame", "speech_ended"):
        assert await module.route_ignored_event(tag, running, journal) == (running, True)

    assert journal.names == ["user.barge_in.ignored"]
    assert "the bot carries on" in capsys.readouterr().out
    running.cancel()


@pytest.mark.parametrize("path", CANCEL_SCRIPTS, ids=script_id)
async def test_barge_in_silences_the_speaker_before_waiting_for_the_reply(path: Path) -> None:
    """The reply is slow to wind down on purpose: the user must not hear that."""
    module = load_script(path)
    journal = FakeJournal()
    events: list[str] = []

    class Transport(FakeTransport):
        async def clear_audio(self) -> None:
            await super().clear_audio()
            events.append("speaker cleared")

    transport = Transport(pending_ms=1_000)
    token_seen = asyncio.Event()

    async def slow_to_stop() -> None:
        await token_seen.wait()
        await asyncio.sleep(0.05)
        events.append("reply ended")

    reply = make_reply(module, asyncio.create_task(slow_to_stop()))
    original_cancel = reply.token.cancel

    def cancel() -> None:
        events.append("token cancelled")
        original_cancel()
        token_seen.set()

    reply.token.cancel = cancel

    left, consumed = await route(module, "speech_started", reply, transport, journal)

    assert events == ["token cancelled", "speaker cleared", "reply ended"]
    assert left is None
    # Not consumed: the coordinator falls through and opens the next STT turn.
    assert consumed is False
    assert journal.names[:2] == ["interruption.start", "interruption.cancel_complete"]
    timing = journal.data("interruption.cancel_complete")
    assert timing["cancel_to_clear_audio_return_ms"] < 40
    assert timing["cancel_to_bot_task_return_ms"] >= 40


@pytest.mark.parametrize("path", CANCEL_SCRIPTS, ids=script_id)
async def test_barge_in_speech_started_becomes_next_stt_turn(path: Path, monkeypatch) -> None:
    module = load_script(path)
    journal = FakeJournal()
    transport = FakeTransport()
    stts = [
        FakeSTT("first question", module.STTEventType.FINAL),
        FakeSTT("interrupting question", module.STTEventType.FINAL),
    ]
    requests: asyncio.Queue[list[dict]] = asyncio.Queue()
    active_agents = 0

    async def fake_run_agent(_client, messages, sentence_queue, token) -> str:
        nonlocal active_agents
        active_agents += 1
        requests.put_nowait(messages)
        try:
            await token.wait()
            await sentence_queue.put(None)
        finally:
            active_agents -= 1
        return "everything the model wrote"

    async def fake_drain(*args) -> None:
        while await args[2].get() is not None:
            pass

    monkeypatch.setattr(module, "run_agent", fake_run_agent)
    monkeypatch.setattr(module, "drain_to_speaker", fake_drain)

    queue: asyncio.Queue = asyncio.Queue()
    task = start_coordinator(module, queue, stts, transport, journal)

    await user_says(queue, "first")
    await asyncio.wait_for(requests.get(), timeout=1)
    await user_says(queue, "interrupt")
    second = await asyncio.wait_for(requests.get(), timeout=1)

    assert stts[0].calls == ["start", "audio:first", "end", "close"]
    assert stts[1].calls == ["start", "audio:interrupt", "end", "close"]
    assert transport.clear_calls == 1
    assert "interruption.start" in journal.names
    # Nothing was played. cancel.py still claims the bot said it all; the
    # versions with a ledger leave the bot out of the history.
    said = [message["content"] for message in second if message["role"] == "assistant"]
    assert said == (["everything the model wrote"] if path.stem == "cancel" else [])

    await stop(task)
    assert active_agents == 0


@pytest.mark.parametrize("path", ALL_SCRIPTS, ids=script_id)
async def test_coordinator_shutdown_closes_incomplete_stt(path: Path) -> None:
    module = load_script(path)
    stt = FakeSTT("unused", module.STTEventType.FINAL)
    queue: asyncio.Queue = asyncio.Queue()
    task = start_coordinator(module, queue, [stt], FakeTransport(), FakeJournal())

    await queue.put(("speech_started", None))
    await stt.started.wait()
    await stop(task)

    assert stt.calls == ["start", "end", "close"]


@pytest.mark.parametrize("path", ALL_SCRIPTS, ids=script_id)
async def test_failed_model_stream_ends_the_reply_and_is_reported(
    path: Path, monkeypatch, capsys
) -> None:
    """The voice half waits for sentences; a dead model must not leave it waiting."""
    module = load_script(path)
    journal = FakeJournal()
    failed = asyncio.Event()

    async def broken_agent(*_args) -> str:
        failed.set()
        raise RuntimeError("401 bad key")

    monkeypatch.setattr(module, "run_agent", broken_agent)
    queue: asyncio.Queue = asyncio.Queue()
    stts = [FakeSTT(text, module.STTEventType.FINAL) for text in ("one", "two")]
    task = start_coordinator(module, queue, stts, FakeTransport(), journal)

    await user_says(queue, "first")
    await asyncio.wait_for(failed.wait(), timeout=1)
    await asyncio.sleep(0.01)
    await queue.put(("speech_started", None))
    await asyncio.wait_for(stts[1].started.wait(), timeout=1)

    assert "401 bad key" in journal.data("bot_task.error")["error"]
    assert "reply failed" in capsys.readouterr().out
    await stop(task)


def test_chapters_9_and_10_close_shared_resources() -> None:
    for path in ALL_SCRIPTS:
        source = path.read_text(encoding="utf-8")
        assert "from contextlib import AsyncExitStack" in source
        assert "resources.push_async_callback(transport.disconnect)" in source
        assert "resources.push_async_callback(close_if_supported, vad)" in source
        assert "resources.push_async_callback(close_if_supported, client)" in source
        assert "resources.push_async_callback(close_if_supported, tts)" in source

    source = ALL_SCRIPTS[-1].read_text(encoding="utf-8")
    assert "resources.push_async_callback(close_if_supported, nr)" in source
    assert "resources.push_async_callback(close_if_supported, aec)" in source


async def test_chapter_10_replay_closes_offline_audio_stages(monkeypatch, tmp_path: Path) -> None:
    path = TEACHING / "10-cleaning-signal" / "replay.py"
    module = load_script(path)
    closed: list[str] = []

    class FakeFilter:
        def __init__(self, name: str) -> None:
            self.name = name

        def version_info(self):
            return {"provider": self.name}

        def feed_reference(self, _chunk) -> None:
            return None

        async def process(self, chunk):
            return chunk

        async def close(self) -> None:
            closed.append(f"{self.name}.close")

    class FakeVAD:
        async def process(self, _chunk):
            if False:
                yield None

        async def close(self) -> None:
            closed.append("vad.close")

    audio_format = module.AudioFormat(sample_rate=16_000, channels=1, sample_width=2)
    frame = b"\0" * 640
    monkeypatch.setattr(module, "_read_wav", lambda _path: (frame, audio_format))
    monkeypatch.setattr(module, "create_noise_reducer", lambda _config: FakeFilter("nr"))
    monkeypatch.setattr(module, "create_echo_canceller", lambda _config: FakeFilter("aec"))
    monkeypatch.setattr(module, "create_vad", lambda _config: FakeVAD())
    monkeypatch.setattr(module, "export_debug_bundle", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "RUNS_DIR", tmp_path)

    await module.run(Path("mic.wav"), Path("ref.wav"), "on", "on")
    assert closed == ["vad.close", "aec.close", "nr.close"]


class CountdownTransport:
    """Reports a shrinking queue, one value per question."""

    def __init__(self, *pending_ms: float) -> None:
        self.pending = list(pending_ms)
        self.clears = 0

    def pending_playout_ms(self) -> float:
        return self.pending.pop(0) if len(self.pending) > 1 else self.pending[0]

    async def clear_audio(self) -> None:
        self.clears += 1
        self.pending = [0.0]


def token_args(module) -> tuple:
    return (module.CancelToken(),) if hasattr(module, "CancelToken") else ()


@pytest.mark.parametrize("path", ALL_SCRIPTS, ids=script_id)
async def test_bot_task_waits_for_queued_playout(path: Path, monkeypatch) -> None:
    module = load_script(path)
    monkeypatch.setattr(module, "PLAYOUT_POLL_S", 0)
    transport = CountdownTransport(60.0, 40.0, 20.0, 0.0)

    await module.wait_for_playout(transport, *token_args(module))

    assert transport.pending == [0.0]
    assert transport.clears == 0


@pytest.mark.parametrize("path", ALL_SCRIPTS, ids=script_id)
async def test_playout_wait_is_bounded_when_preroll_never_fills(path: Path, monkeypatch) -> None:
    module = load_script(path)
    monkeypatch.setattr(module, "PLAYOUT_POLL_S", 0.001)
    monkeypatch.setattr(module, "PLAYOUT_MARGIN_S", 0.05)

    # Two queued frames below the pre-roll threshold: playback never starts.
    transport = CountdownTransport(40.0)
    await asyncio.wait_for(
        module.wait_for_playout(transport, *token_args(module)),
        timeout=1,
    )
    # The stale frames are discarded, so a later reply cannot prime the
    # queue and play them first.
    assert transport.clears == 1
    assert transport.pending_playout_ms() == 0


@pytest.mark.parametrize("path", ALL_SCRIPTS, ids=script_id)
async def test_sending_waits_while_plenty_of_audio_is_queued(path: Path, monkeypatch) -> None:
    module = load_script(path)
    monkeypatch.setattr(module, "PLAYOUT_POLL_S", 0)
    limit = float(module.MAX_QUEUED_MS)
    transport = CountdownTransport(limit + 40, limit + 20, limit, 0.0)

    await asyncio.wait_for(module.wait_for_room(transport, *token_args(module)), timeout=1)

    assert transport.pending == [0.0]


@pytest.mark.parametrize("path", CANCEL_SCRIPTS, ids=script_id)
async def test_barge_in_releases_a_reply_that_waits_for_room(path: Path) -> None:
    module = load_script(path)
    token = module.CancelToken()
    full = CountdownTransport(module.MAX_QUEUED_MS + 1_000)
    waiting = asyncio.create_task(module.wait_for_room(full, token))
    await asyncio.sleep(0)
    assert not waiting.done()

    token.cancel()
    await asyncio.wait_for(waiting, timeout=1)


@pytest.mark.parametrize("path", CANCEL_SCRIPTS, ids=script_id)
async def test_speech_during_playout_tail_still_interrupts(path: Path, monkeypatch) -> None:
    module = load_script(path)
    journal = FakeJournal()
    # Everything is made and queued, but the speaker is still playing.
    transport = FakeTransport(pending_ms=60_000)
    stts = [
        FakeSTT("first question", module.STTEventType.FINAL),
        FakeSTT("interrupting question", module.STTEventType.FINAL),
    ]
    bot_starts: asyncio.Queue[None] = asyncio.Queue()
    drained = asyncio.Event()

    async def fake_run_agent(_client, _messages, sentence_queue, _token) -> str:
        bot_starts.put_nowait(None)
        await sentence_queue.put(None)
        return ""

    async def fake_drain(*args) -> None:
        while await args[2].get() is not None:
            pass
        drained.set()

    monkeypatch.setattr(module, "run_agent", fake_run_agent)
    monkeypatch.setattr(module, "drain_to_speaker", fake_drain)
    monkeypatch.setattr(module, "PLAYOUT_POLL_S", 0.001)

    queue: asyncio.Queue = asyncio.Queue()
    task = start_coordinator(module, queue, stts, transport, journal)

    await user_says(queue, "first")
    await asyncio.wait_for(bot_starts.get(), timeout=1)
    await asyncio.wait_for(drained.wait(), timeout=1)
    await user_says(queue, "interrupt")
    await asyncio.wait_for(bot_starts.get(), timeout=1)

    assert transport.clear_calls == 1
    assert "interruption.start" in journal.names
    assert stts[1].calls == ["start", "audio:interrupt", "end", "close"]
    await stop(task)


@pytest.mark.parametrize("path", ALL_SCRIPTS, ids=script_id)
def test_bundle_is_written_to_the_chapter_from_any_directory(
    path: Path, monkeypatch, tmp_path: Path, capsys
) -> None:
    module = load_script(path)
    monkeypatch.setattr(module, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.chdir(tmp_path)

    module.write_bundle(module.InMemoryRingBuffer(capacity=10), "session")

    assert (tmp_path / "runs" / "session.bundle").is_file()
    assert str(tmp_path / "runs" / "session.bundle") in capsys.readouterr().out
