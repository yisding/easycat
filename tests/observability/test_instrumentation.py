"""The spans and metrics that a session sends to OpenTelemetry."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator, Iterator
from types import ModuleType
from typing import Any

import pytest

from easycat._internal import telemetry
from easycat._internal.telemetry import _get_meter, _get_tracer
from easycat.agents.base import AgentBridgeEvent
from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.audio.queue import BoundedAudioQueue, DropPolicy
from easycat.cancel import CancelToken
from easycat.events import EventBus, Interruption
from easycat.journal import InMemoryRingBuffer
from easycat.session._journal_sink import SessionJournalSink
from easycat.session._run_context import RunContext
from easycat.session._stages.agent import AgentStage
from easycat.session._stages.audio import AudioStage
from easycat.session._stages.stt import STTStage
from easycat.session._stages.transport import TransportStage
from easycat.session._stages.vad import VADStage
from easycat.session._turn_context import TurnContext
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeTransport
from tests._sessions import make_text_session
from tests.observability._observability_helpers import _FakeMeter, _FakeTracer

_CHUNK = AudioChunk(data=b"\x01\x02\x03\x04", format=PCM16_MONO_16K)


async def _run(stage: Any, payload: Any = _CHUNK) -> Any:
    run = RunContext(run_id="r1", session_id="s1", runtime_mode="chained_pipeline")
    return await stage.execute(payload, run, TurnContext(turn_id="t1", cancel_token=CancelToken()))


class _Broken:
    """Takes the place of any provider and fails at once."""

    async def run(self, _text: str) -> str:
        raise RuntimeError("it broke")

    async def send_audio(self, _chunk: AudioChunk) -> bool:
        raise RuntimeError("it broke")

    async def process(self, _chunk: AudioChunk) -> AudioChunk:
        raise RuntimeError("it broke")


class _BrokenVAD:
    async def process(self, _chunk: AudioChunk) -> AsyncIterator[Any]:
        raise RuntimeError("it broke")
        yield


class _SilentVAD:
    async def process(self, _chunk: AudioChunk) -> AsyncIterator[Any]:
        return
        yield


class _PassThrough:
    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk


# ── Without OpenTelemetry ────────────────────────────────────────


def test_without_opentelemetry_only_the_names_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        telemetry, "sanitize_attributes", lambda *_: pytest.fail("nobody would read the values")
    )

    with telemetry.span("easycat.agent.invoke", {"easycat.stage": "agent"}):
        pass
    telemetry.record_histogram("easycat.stage.latency", 0.01, {"easycat.stage": "agent"})
    telemetry.increment_counter("easycat.turns.total", attributes={"easycat.result": "pass"})
    telemetry.observe_gauge("easycat.queue.depth", 1, {"easycat.stage": "tts"})

    with pytest.raises(ValueError, match="forbidden observability attribute: raw_text"):
        telemetry.span("easycat.agent.invoke", {"raw_text": "secret"})
    with pytest.raises(ValueError, match="unsupported observability attribute: unknown"):
        telemetry.increment_counter("easycat.turns.total", attributes={"unknown": "x"})


async def test_the_audio_that_goes_out_costs_no_metric_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*_args: object, **_kwargs: object) -> None:
        pytest.fail("there is no meter")

    monkeypatch.setattr(telemetry, "increment_counter", unexpected)
    monkeypatch.setattr(telemetry, "record_histogram", unexpected)

    assert await _run(TransportStage(FakeTransport()), b"\x00\x00") is True


@pytest.fixture
def _new_lookup() -> Iterator[None]:
    for lookup in (_get_meter, _get_tracer):
        lookup.cache_clear()
    yield
    for lookup in (_get_meter, _get_tracer):
        lookup.cache_clear()


@pytest.mark.usefixtures("_new_lookup")
def test_the_tracer_and_the_meter_are_looked_up_once(monkeypatch: pytest.MonkeyPatch) -> None:
    lookups: list[str] = []

    def module(name: str, **members: Any) -> ModuleType:
        fake = ModuleType(name)
        vars(fake).update(members)
        monkeypatch.setitem(sys.modules, name, fake)
        return fake

    metrics = module("opentelemetry.metrics", get_meter=lambda name: lookups.append(name) or "m")
    trace = module("opentelemetry.trace", get_tracer=lambda name: lookups.append(name) or "t")
    module("opentelemetry", metrics=metrics, trace=trace)

    assert [_get_meter(), _get_meter(), _get_tracer(), _get_tracer()] == ["m", "m", "t", "t"]
    assert lookups == ["easycat", "easycat"]


@pytest.mark.usefixtures("_new_lookup")
def test_a_missing_package_is_looked_up_once(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("opentelemetry", "opentelemetry.metrics", "opentelemetry.trace"):
        monkeypatch.setitem(sys.modules, name, None)

    for lookup in (_get_meter, _get_tracer):
        assert lookup() is None
        assert lookup() is None
        assert lookup.cache_info().misses == 1


# ── Turns ────────────────────────────────────────────────────────


async def test_a_text_turn_sends_its_spans(tracer: _FakeTracer) -> None:
    assert await make_text_session(debug="off").send_text("hello") == "You said hello"

    assert [name for name, _attributes in tracer.started] == [
        "easycat.session",
        "easycat.agent.invoke",
        "easycat.turn.commit",
    ]


async def test_a_text_turn_sends_its_metrics(meter: _FakeMeter) -> None:
    await make_text_session(debug="off").send_text("hello")

    assert meter.histograms["easycat.turn.latency"].records
    assert meter.counters["easycat.turns.total"].adds == [
        (1, {"easycat.surface": "agent_bridge", "easycat.result": "pass"})
    ]


async def test_a_tool_call_sends_a_span(tracer: _FakeTracer) -> None:
    class ToolBridge(_TestBridgeBase):
        async def invoke(self, turn_input, recorder, cancel_token=None):
            yield AgentBridgeEvent(kind="tool_started", tool_name="calc", call_id="c1")
            yield AgentBridgeEvent(kind="tool_result", call_id="c1", result="42")
            yield AgentBridgeEvent(kind="done", text="answer: 42")

    assert await make_text_session(ToolBridge, debug="off").send_text("compute") == "answer: 42"
    assert "easycat.agent.tool" in [name for name, _attributes in tracer.started]


async def test_a_failed_turn_is_counted_and_says_where_it_failed(meter: _FakeMeter) -> None:
    with pytest.raises(RuntimeError, match="it broke") as error:
        await make_text_session(_Broken, debug="off").send_text("hi")

    notes = error.value.__notes__
    assert "stage=agent" in notes
    for start in ("elapsed_ms=", "session_id=", "turn_id=turn-"):
        assert any(note.startswith(start) for note in notes)
    [(count, attributes)] = meter.counters["easycat.session.errors.total"].adds
    assert count == 1
    assert attributes["easycat.surface"] == "agent_bridge"
    assert attributes["easycat.error_type"] == "RuntimeError"


async def test_an_interruption_is_counted_without_its_ids(meter: _FakeMeter) -> None:
    bus = EventBus()
    SessionJournalSink(
        event_bus=bus,
        journal=InMemoryRingBuffer(),
        session_id="session-a",
        current_turn_id=lambda turn_id=None: turn_id,
    ).subscribe()

    await bus.emit(Interruption(session_id="event-session", turn_id="t1"))

    assert meter.counters["easycat.interruption.total"].adds == [(1, {"easycat.surface": "vad"})]


# ── Stages ───────────────────────────────────────────────────────


async def test_audio_that_goes_out_sends_a_span_and_two_counters(
    tracer: _FakeTracer, meter: _FakeMeter
) -> None:
    assert await _run(TransportStage(FakeTransport()), b"\x01\x02\x03\x04") is True

    assert tracer.started == [
        ("easycat.transport.send", {"easycat.stage": "transport", "easycat.surface": "tts"})
    ]
    assert meter.counters["easycat.audio.bytes.total"].adds == [(4, {"easycat.surface": "tts"})]
    assert meter.counters["easycat.audio.frames.total"].adds == [(1, {"easycat.surface": "tts"})]


async def test_audio_that_the_transport_drops_has_its_own_result(meter: _FakeMeter) -> None:
    assert await _run(TransportStage(FakeTransport(accepted=False))) is False

    [(duration, attributes)] = meter.histograms["easycat.stage.latency"].records
    assert duration >= 0
    assert attributes == {"easycat.stage": "transport", "easycat.result": "drop"}


async def test_the_vad_sends_a_span(tracer: _FakeTracer) -> None:
    await _run(VADStage(_SilentVAD()))

    assert tracer.started == [
        ("easycat.vad.detect", {"easycat.stage": "vad", "easycat.surface": "stt"})
    ]


@pytest.mark.parametrize(
    ("stage", "payload", "surface", "provider"),
    [
        (lambda: TransportStage(_Broken()), b"\x00\x00", "tts", "_broken"),
        (lambda: VADStage(_BrokenVAD()), _CHUNK, "stt", "_brokenvad"),
        (lambda: STTStage(_Broken()), b"\x00\x00", "stt", "_broken"),
        # The echo canceller failed, so the noise reducer after it must not get the blame.
        (
            lambda: AudioStage(_PassThrough(), echo_canceller=_Broken()),
            _CHUNK,
            "stt",
            "_broken",
        ),
        # Every agent runs inside an AgentRunner.
        (lambda: AgentStage(_Broken()), "hi", "agent_bridge", "agentrunner"),
    ],
    ids=["transport", "vad", "stt", "echo canceller", "agent"],
)
async def test_an_error_is_counted_for_the_provider_that_failed(
    stage: Any, payload: Any, surface: str, provider: str, meter: _FakeMeter
) -> None:
    with pytest.raises(RuntimeError, match="it broke"):
        await _run(stage(), payload)

    attributes = {
        "easycat.surface": surface,
        "easycat.provider": provider,
        "easycat.error_type": "RuntimeError",
    }
    assert meter.counters["easycat.provider.errors.total"].adds == [(1, attributes)]


# ── The audio queue ──────────────────────────────────────────────

_QUEUE = {"easycat.stage": "audio_queue"}


async def test_the_queue_counts_what_it_drops(meter: _FakeMeter) -> None:
    queue = BoundedAudioQueue(max_size=1, policy=DropPolicy.DROP_NEWEST)

    assert await queue.put(_CHUNK)
    assert not await queue.put(_CHUNK)

    assert meter.counters["easycat.queue.dropped.total"].adds == [(1, _QUEUE)]
    assert meter.gauges["easycat.queue.depth"].collect() == [(1, _QUEUE)]


async def test_the_depth_of_the_queue_is_right_after_a_wait_and_a_close(meter: _FakeMeter) -> None:
    queue = BoundedAudioQueue(max_size=1, policy=DropPolicy.BLOCK, block_timeout=1.0)
    assert await queue.put(_CHUNK)

    reader = asyncio.create_task(queue.get())
    assert await queue.put(_CHUNK)
    await reader
    assert meter.gauges["easycat.queue.depth"].collect() == [(1, _QUEUE)]

    queue.close()
    assert meter.gauges["easycat.queue.depth"].collect() == [(0, _QUEUE)]
