"""How long a caller waits for the bot's answer, measured against the real providers.

``test_single_full_stack_latency_probe`` takes one turn with everything switched on. It runs
every night. ``test_latency_benchmark_by_pipeline_flags`` switches on one part of the pipeline
at a time, and fails when a part costs more than its budget. It runs before a release.

    OPENAI_API_KEY=... uv run pytest tests/e2e/test_latency_benchmark.py -m latency -s

``EASYCAT_BENCHMARK_STT``, ``EASYCAT_BENCHMARK_TTS`` and ``EASYCAT_BENCHMARK_LLM`` name other
models to measure. For comparison: people answer each other within 300 ms, an answer within
800 ms feels quick, and the model and the first synthesized audio take most of the time.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from typing import Any

import pytest

from easycat import VoiceApp
from easycat._internal.extras import is_installed
from easycat.bundles.percentiles import LatencyPercentileStats
from easycat.events import (
    AgentDelta,
    AgentRequestStarted,
    Event,
    STTFinal,
    TTSAudio,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.transports.websocket import WebSocketConnectionTransport
from tests.e2e._clients import WSVoiceClient
from tests.e2e._samples import append_sample, p95_over_budget

pytestmark = [
    pytest.mark.integration_socket,
    pytest.mark.integration_live,
    pytest.mark.latency,
    pytest.mark.provider_openai,
    pytest.mark.slow,
    pytest.mark.surface_agent,
    pytest.mark.surface_stt,
    pytest.mark.surface_transport,
    pytest.mark.surface_tts,
]

_STT = os.environ.get("EASYCAT_BENCHMARK_STT", "openai-realtime")
_TTS = os.environ.get("EASYCAT_BENCHMARK_TTS", "openai/gpt-4o-mini-tts")
_LLM = os.environ.get("EASYCAT_BENCHMARK_LLM", "gpt-5.4")

_SAMPLE_RATE = 16000


# ── What is measured ─────────────────────────────────────────────


#: The part of a turn that each stage covers, from one moment to another.
_STAGES = {
    "detection": ("client stopped speaking", "VADStopSpeaking"),
    "stt": ("VADStopSpeaking", "STTFinal"),
    "stt_finalize_close": ("STTFinal", "AgentRequestStarted"),
    "agent_request_start": ("VADStopSpeaking", "AgentRequestStarted"),
    "llm_ttft": ("AgentRequestStarted", "AgentDelta"),
    "tts_ttfb": ("AgentDelta", "TTSAudio"),
    "transport": ("TTSAudio", "client heard the bot"),
    "interruption_cutoff": ("client interrupted", "playback cleared"),
    "total": ("client stopped speaking", "client heard the bot"),
}


@dataclass(frozen=True)
class Condition:
    """The parts of the pipeline that a sample was taken with."""

    id: str
    label: str
    debug: Any = "off"
    noise_reduction: bool = False
    echo_cancellation: bool = False
    smart_turn: bool = False

    @property
    def is_installed(self) -> bool:
        return (
            (not self.noise_reduction or is_installed("pyrnnoise"))
            and (not self.echo_cancellation or is_installed("livekit"))
            and (not self.smart_turn or is_installed("onnxruntime"))
        )


_CONDITIONS = [
    Condition("B", "baseline"),
    Condition("L", "journal in memory", debug="light"),
    Condition("F", "journal in SQLite", debug="full"),
    Condition("N", "noise reduction", noise_reduction=True),
    Condition("A", "echo cancellation", echo_cancellation=True),
    Condition("S", "smart turn", smart_turn=True),
    Condition("X", "full stack", debug="full", noise_reduction=True, echo_cancellation=True),
]
_WARMUP_SAMPLES = 1
_SAMPLES = 3
_ATTEMPTS = 2

# All budgets are in milliseconds. They leave room for the jitter of a provider, and catch
# a stage that got several times slower.
_LONGEST_TURN = 8000.0
_MEDIAN_BUDGETS = {"B": 5000.0, "X": 4500.0}
_OVERHEAD_BUDGETS = {"L": 400.0, "F": 800.0, "N": 500.0, "A": 500.0, "S": 800.0}
_P95_BUDGETS = {"llm_ttft": 2500.0, "tts_ttfb": 1500.0, "interruption_cutoff": 400.0}


# ── One turn ─────────────────────────────────────────────────────


class _Moments:
    """When each thing of a turn first happened, on the clock of this process."""

    def __init__(self) -> None:
        self._times: dict[str, float] = {}

    def __contains__(self, name: str) -> bool:
        return name in self._times

    def mark(self, name: str, at: float | None = None) -> None:
        self._times.setdefault(name, time.monotonic() if at is None else at)

    def mark_event(self, event: Event) -> None:
        self.mark(type(event).__name__, event.timestamp)

    def mark_interruption(self, event: VADStartSpeaking) -> None:
        if "client heard the bot" in self:
            self.mark("client interrupted", event.timestamp)

    def stages_ms(self) -> dict[str, float]:
        return {
            stage: (self._times[end] - self._times[start]) * 1000.0
            for stage, (start, end) in _STAGES.items()
            if start in self and end in self
        }


def _make_app(condition: Condition) -> VoiceApp:
    from agents import Agent, ModelSettings  # type: ignore[import-untyped]
    from openai.types.shared import Reasoning

    return VoiceApp(
        Agent(
            name="latency_probe",
            instructions="Reply in one short sentence.",
            model=_LLM,
            model_settings=ModelSettings(reasoning=Reasoning(effort="none")),
        ),
        stt=_STT,
        tts=_TTS,
        debug=condition.debug,
        noise_reduction=condition.noise_reduction,
        echo_cancellation=condition.echo_cancellation,
        smart_turn=condition.smart_turn,
    )


@asynccontextmanager
async def _saying(client: WSVoiceClient, pcm: bytes) -> AsyncIterator[None]:
    """Send audio at the pace of a microphone for as long as the block runs."""
    sending = asyncio.create_task(client.send_pcm_realtime(pcm, sample_rate=_SAMPLE_RATE))
    try:
        yield
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


async def _take_turn(
    condition: Condition, question: pathlib.Path, ws_server_factory: Any
) -> dict[str, float]:
    """Ask one question, interrupt the answer, and return how long each stage took."""
    moments = _Moments()

    class Transport(WebSocketConnectionTransport):
        async def clear_audio(self) -> None:
            await super().clear_audio()
            if "client heard the bot" in moments:
                moments.mark("playback cleared")

    async def build(ws: Any) -> Any:
        session = _make_app(condition).session(Transport(ws))
        session.on(
            (VADStopSpeaking, STTFinal, AgentRequestStarted, AgentDelta, TTSAudio),
            moments.mark_event,
        )
        session.on(VADStartSpeaking, moments.mark_interruption)
        return session

    handle = await ws_server_factory(build)

    async def wait_for(what: str, happened: Callable[[], bool], *, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while not happened():
            if handle.exception is not None or time.monotonic() > deadline:
                raise RuntimeError(
                    f"no {what} within {timeout:.0f} s, only {moments.stages_ms()}"
                ) from handle.exception
            await asyncio.sleep(0.01)

    speech = question.read_bytes()
    async with WSVoiceClient(handle.url) as client:
        await client.wait_for_ready()
        await client.negotiate_config(sample_rate=_SAMPLE_RATE)
        await client.send_pcm_realtime(speech, sample_rate=_SAMPLE_RATE)
        moments.mark("client stopped speaking")
        if "VADStopSpeaking" in moments:
            raise RuntimeError("the turn ended in a pause of the question; use another question")

        async with _saying(client, bytes(_SAMPLE_RATE * 2)):  # One second of silence.
            await wait_for("answer", lambda: client.first_binary_ts is not None, timeout=20.0)
        moments.mark("client heard the bot", client.first_binary_ts)

        async with _saying(client, speech):
            await wait_for("silence", lambda: "playback cleared" in moments, timeout=5.0)
    return moments.stages_ms()


async def _sample(
    condition: Condition,
    question: pathlib.Path,
    ws_server_factory: Any,
    *,
    attempts: int = 1,
    is_warmup: bool = False,
) -> dict[str, float]:
    """Take a turn, and keep its numbers or the type of its error for later comparison."""
    settings = asdict(condition)
    settings |= {"stt": _STT, "tts": _TTS, "llm": _LLM, "warmup": is_warmup}
    condition_id = settings.pop("id")
    while True:
        attempts -= 1
        try:
            stages_ms = await _take_turn(condition, question, ws_server_factory)
        except Exception as error:
            print(f"[latency] {condition_id} failed: {error}")
            if attempts > 0:
                continue
            append_sample(condition_id, **settings, failure=type(error).__name__)
            raise
        append_sample(condition_id, **settings, stages_ms=stages_ms)
        return stages_ms


@pytest.fixture
def question(voice_fixtures: dict[str, pathlib.Path]) -> pathlib.Path:
    pytest.importorskip("agents")
    return voice_fixtures["question"]


async def test_single_full_stack_latency_probe(
    question: pathlib.Path, ws_server_factory: Any
) -> None:
    everything = Condition(
        "single_full_stack_latency_probe",
        "everything",
        debug="full",
        noise_reduction=True,
        echo_cancellation=True,
        smart_turn=True,
    )

    stages_ms = await _sample(everything, question, ws_server_factory)

    print(f"\n[latency] {stages_ms}")
    assert stages_ms["total"] < _LONGEST_TURN


# ── The benchmark ────────────────────────────────────────────────


def _median(samples: list[dict[str, float]], stage: str) -> float:
    median = LatencyPercentileStats.from_values([sample.get(stage) for sample in samples]).p50
    return float("nan") if median is None else median


def _print_medians(results: dict[str, list[dict[str, float]]]) -> None:
    print("\n[latency] medians in ms")
    for condition in _CONDITIONS:
        print(f"  {condition.id}: {condition.label}")
    print(" " * 20 + "".join(f"{condition_id:>7}" for condition_id in results))
    for stage, (start, end) in _STAGES.items():
        medians = "".join(f"{_median(samples, stage):>7.0f}" for samples in results.values())
        print(f"{stage:<20}{medians}  {start} -> {end}")


def _violations(results: dict[str, list[dict[str, float]]]) -> list[str]:
    """Name every budget that was exceeded, so that one run shows all that got slower."""
    violations = []
    totals = {condition_id: _median(samples, "total") for condition_id, samples in results.items()}
    for condition_id, samples in results.items():
        slowest = max(sample["total"] for sample in samples)
        if slowest > _LONGEST_TURN:
            violations.append(f"{condition_id} took {slowest:.0f} ms for one turn")
        by_stage = {
            stage: [sample[stage] for sample in samples if stage in sample] for stage in _STAGES
        }
        violations += [
            f"{condition_id} {text}" for text in p95_over_budget(by_stage, _P95_BUDGETS)
        ]
        budget = _MEDIAN_BUDGETS.get(condition_id)
        if budget is not None and totals[condition_id] > budget:
            violations.append(f"{condition_id} median {totals[condition_id]:.0f} > {budget:.0f}")
        overhead = totals[condition_id] - totals.get("B", float("nan"))
        if overhead > _OVERHEAD_BUDGETS.get(condition_id, float("inf")):
            violations.append(f"{condition_id} adds {overhead:.0f} ms to the baseline")
    return violations


# Up to 28 live turns, about 3-5 minutes in all.
@pytest.mark.timeout(900)
async def test_latency_benchmark_by_pipeline_flags(
    question: pathlib.Path, ws_server_factory: Any
) -> None:
    results: dict[str, list[dict[str, float]]] = {}
    for condition in _CONDITIONS:
        if not condition.is_installed:
            print(f"[latency] {condition.id} skipped: its packages are not installed")
            continue
        for index in range(_WARMUP_SAMPLES + _SAMPLES):
            is_warmup = index < _WARMUP_SAMPLES
            try:
                stages_ms = await _sample(
                    condition,
                    question,
                    ws_server_factory,
                    attempts=_ATTEMPTS,
                    is_warmup=is_warmup,
                )
            except Exception:  # noqa: BLE001, S112 a provider may fail; _sample has kept it
                continue
            if not is_warmup:
                results.setdefault(condition.id, []).append(stages_ms)

    _print_medians(results)
    assert results, "every sample failed"
    assert _violations(results) == []
