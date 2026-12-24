"""Keep Chapter 2's streaming run tidy: no leaked task, socket, or microphone.

The fakes log every call, so each test can check what was cleaned up and in
which order when a different step fails.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from easycat.audio.format import PCM16_MONO_24K, AudioChunk
from easycat.events import STTEvent, STTEventType
from easycat.journal import InMemoryRingBuffer

pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "02-transcribe"


def _load_streaming():
    spec = importlib.util.spec_from_file_location(
        "teaching_ch02_streaming_lifecycle", CHAPTER / "streaming.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ScriptedTransport:
    def __init__(self, log: list[str], fail_at: str | None) -> None:
        self.log = log
        self.fail_at = fail_at
        self.input_started = False

    async def connect(self) -> None:
        self.log.append("transport.connect")
        if self.fail_at == "connect":
            raise RuntimeError("transport connect failed")
        if self.fail_at == "speaker":
            self.log.append("transport.input.start")
            self.input_started = True
            raise RuntimeError("transport output start failed")

    async def receive_audio(self):
        self.log.append("transport.receive")
        yield AudioChunk(data=b"\x00\x10" * 480, format=PCM16_MONO_24K)

    async def disconnect(self) -> None:
        if self.input_started:
            self.log.append("transport.input.stop")
            self.input_started = False
        self.log.append("transport.disconnect")


class ScriptedSTT:
    def __init__(self, log: list[str], fail_at: str | None) -> None:
        self.log = log
        self.fail_at = fail_at
        self.events_started = asyncio.Event()
        self.ended = asyncio.Event()

    async def start_stream(self) -> None:
        self.log.append("stt.start")
        if self.fail_at == "start":
            raise RuntimeError("stt start failed")

    async def send_audio(self, _chunk) -> None:
        self.log.append("stt.send")
        # Let the event reader reach its wait, so that the failing case shows
        # it being cancelled before cleanup begins.
        await self.events_started.wait()
        if self.fail_at == "send":
            raise RuntimeError("stt send failed")

    async def end_stream(self) -> None:
        if not self.ended.is_set():
            self.log.append("stt.end")
            self.ended.set()

    async def events(self):
        self.log.append("stt.events.start")
        self.events_started.set()
        try:
            await self.ended.wait()
        except asyncio.CancelledError:
            self.log.append("stt.events.cancelled")
            raise
        self.log.append("stt.event.final")
        yield STTEvent(type=STTEventType.FINAL, text="scripted transcript")

    async def close(self) -> None:
        self.log.append("stt.close")


def _root_message(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return str(exc)


CASES = {
    None: (
        None,
        [
            "transport.connect",
            "stt.start",
            "transport.receive",
            "stt.send",
            "stt.events.start",
            "stt.end",
            "stt.event.final",
            "stt.close",
            "transport.disconnect",
        ],
    ),
    "connect": (
        "transport connect failed",
        ["transport.connect", "stt.close", "transport.disconnect"],
    ),
    # The microphone had already opened when the speaker failed.
    "speaker": (
        "transport output start failed",
        [
            "transport.connect",
            "transport.input.start",
            "stt.close",
            "transport.input.stop",
            "transport.disconnect",
        ],
    ),
    "start": (
        "stt start failed",
        ["transport.connect", "stt.start", "stt.close", "transport.disconnect"],
    ),
    "send": (
        "stt send failed",
        [
            "transport.connect",
            "stt.start",
            "transport.receive",
            "stt.send",
            "stt.events.start",
            "stt.events.cancelled",
            "stt.end",
            "stt.close",
            "transport.disconnect",
        ],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", CASES)
async def test_streaming_cleans_up_in_order_whichever_step_fails(fail_at: str | None) -> None:
    expected_error, expected_log = CASES[fail_at]
    log: list[str] = []
    tasks_before = asyncio.all_tasks()

    error = None
    try:
        await _load_streaming().run_streaming(
            ScriptedSTT(log, fail_at),
            ScriptedTransport(log, fail_at),
            InMemoryRingBuffer(capacity=20),
            "ch02-lifecycle",
            duration_s=0,
        )
    except Exception as exc:  # noqa: BLE001 - each case checks the failure it caused
        error = _root_message(exc)

    assert error == expected_error
    assert log == expected_log
    assert asyncio.all_tasks() == tasks_before


def test_streaming_source_uses_distinct_task_and_resource_scopes() -> None:
    source = (CHAPTER / "streaming.py").read_text(encoding="utf-8")

    assert "async with AsyncExitStack() as resources" in source
    assert "async with asyncio.TaskGroup() as streams" in source
    assert "resources.push_async_callback(transport.disconnect)" in source
    assert "resources.push_async_callback(close_if_supported, stt)" in source
    assert "resources.push_async_callback(stt.end_stream)" in source
    assert "asyncio.gather(feed_audio(), consume_events())" not in source
