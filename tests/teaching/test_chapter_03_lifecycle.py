"""Chapter 3's parrot is wrong about turns on purpose. It must still start and stop cleanly."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest

from easycat.events import Error, ErrorStage, EventBus, STTEvent, STTEventType
from easycat.runtime import InMemoryRingBuffer

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "03-parrot-naive"


def _load_main():
    spec = importlib.util.spec_from_file_location("teaching_ch03_lifecycle", CHAPTER / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class ScriptedTransport:
    def __init__(self, log: list[str], provider_started: asyncio.Event, fail: str) -> None:
        self.log = log
        self.provider_started = provider_started
        self.fail = fail

    async def connect(self) -> None:
        self.log.append("transport.connect")
        if self.fail == "connect":
            raise RuntimeError("transport connect failed")

    async def receive_audio(self):
        self.log.append("transport.receive")
        if self.fail == "feed":
            await self.provider_started.wait()
            self.log.append("transport.receive.failed")
            raise RuntimeError("microphone receive failed")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.log.append("transport.receive.cancelled")
            raise
        if False:
            yield None

    async def disconnect(self) -> None:
        self.log.append("transport.disconnect")


class ScriptedSTT:
    def __init__(
        self, log: list[str], provider_started: asyncio.Event, fail: str, event_bus: EventBus
    ) -> None:
        self.log = log
        self.provider_started = provider_started
        self.fail = fail
        self.event_bus = event_bus
        self.emit_task: asyncio.Task[None] | None = None

    async def start_stream(self) -> None:
        self.log.append("stt.start")
        if self.fail == "start":
            raise RuntimeError("stt start failed")

    async def send_audio(self, _chunk) -> None:
        self.log.append("stt.send")

    async def events(self):
        self.log.append("stt.events.start")
        self.provider_started.set()
        if self.fail == "feed":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.log.append("stt.events.cancelled")
                raise
        yield STTEvent(type=STTEventType.FINAL, text="scripted")
        self.log.append("stt.events.end")
        if self.fail == "event_stream":
            error = Error(
                exception=ConnectionError("stt websocket died"),
                stage=ErrorStage.STT,
                provider="scripted",
            )
            self.emit_task = asyncio.create_task(self.event_bus.emit(error))

    async def end_stream(self) -> None:
        self.log.append("stt.end")

    async def close(self) -> None:
        self.log.append("stt.close")


def _root_message(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        return _root_message(exc.exceptions[0])
    return str(exc)


@pytest.mark.parametrize(
    ("fail", "error", "events"),
    [
        (
            "connect",
            "transport connect failed",
            ["transport.connect", "stt.close", "transport.disconnect"],
        ),
        (
            "start",
            "stt start failed",
            ["transport.connect", "stt.start", "stt.close", "transport.disconnect"],
        ),
        (
            "feed",
            "microphone receive failed",
            [
                "transport.connect",
                "stt.start",
                "transport.receive",
                "stt.events.start",
                "transport.receive.failed",
                "stt.events.cancelled",
                "stt.end",
                "stt.close",
                "transport.disconnect",
            ],
        ),
        (
            "event_stream",
            "stt websocket died",
            [
                "transport.connect",
                "stt.start",
                "transport.receive",
                "stt.events.start",
                "stt.events.end",
                "transport.receive.cancelled",
                "stt.end",
                "stt.close",
                "transport.disconnect",
            ],
        ),
        (
            "nothing",
            None,
            [
                "transport.connect",
                "stt.start",
                "transport.receive",
                "stt.events.start",
                "stt.events.end",
                "transport.receive.cancelled",
                "stt.end",
                "stt.close",
                "transport.disconnect",
            ],
        ),
    ],
)
async def test_run_parrot_releases_everything_it_acquired(
    fail: str, error: str | None, events: list[str]
) -> None:
    chapter = _load_main()
    log: list[str] = []
    provider_started = asyncio.Event()
    provider_errors: list[BaseException] = []
    event_bus = EventBus()
    event_bus.subscribe(Error, lambda event: provider_errors.append(event.exception))

    seen = None
    try:
        await chapter.run_parrot(
            ScriptedSTT(log, provider_started, fail, event_bus),
            ScriptedTransport(log, provider_started, fail),
            InMemoryRingBuffer(capacity=20),
            provider_errors,
        )
    except Exception as exc:  # noqa: BLE001 - compare the root cause, whatever wraps it
        seen = _root_message(exc)

    assert seen == error
    assert log == events


def test_parrot_carries_chapter_2_lifetime_scopes_forward() -> None:
    source = (CHAPTER / "main.py").read_text(encoding="utf-8")

    assert "async with AsyncExitStack() as resources" in source
    assert "async with asyncio.TaskGroup() as streams" in source
    assert "resources.push_async_callback(transport.disconnect)" in source
    assert "resources.push_async_callback(close_if_supported, stt)" in source
    assert "resources.push_async_callback(stt.end_stream)" in source
    assert "except* ParrotEventStreamEndedError" in source
    assert "provider_errors.append(event.exception)" in source
    assert "asyncio.gather(" not in source
