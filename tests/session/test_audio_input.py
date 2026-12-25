"""The receive loop: each frame goes to the VAD and the STT, and a bad one is skipped."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from easycat._internal import telemetry
from easycat.audio.format import AudioChunk
from easycat.cancel import CancelToken
from easycat.events import (
    AudioIn,
    Error,
    ErrorStage,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._audio_input import _MAX_CONSECUTIVE_CHUNK_ERRORS
from easycat.session._turn_context import TurnContext
from tests.observability._observability_helpers import _FakeMeter, _FakeTracer
from tests.session._audio_helpers import (
    _FakeTransport,
    _make_chunk,
    _make_loud_chunk,
    make_audio,
)


@pytest.mark.asyncio
async def test_ingress_emits_audio_in_for_each_chunk():
    chunks = [_make_chunk(byte_value=i + 1) for i in range(3)]
    transport = _FakeTransport(chunks=chunks)
    audio, state = make_audio(transport=transport)

    await audio.input._run_pipeline()

    audio_ins = [evt for evt in state["emitted"] if isinstance(evt, AudioIn)]
    assert len(audio_ins) == 3


@pytest.mark.asyncio
async def test_ingress_skips_stt_when_inactive():
    chunks = [_make_chunk() for _ in range(2)]
    transport = _FakeTransport(chunks=chunks)
    audio, state = make_audio(transport=transport, is_stt_active=False)

    await audio.input._run_pipeline()

    assert len(state["stt"].received) == 0


@pytest.mark.asyncio
async def test_ingress_feeds_stt_when_active():
    chunks = [_make_chunk() for _ in range(2)]
    transport = _FakeTransport(chunks=chunks)
    turn = TurnContext(turn_id="t1", cancel_token=CancelToken())
    audio, state = make_audio(
        transport=transport,
        is_stt_active=True,
        current_turn=turn,
    )

    await audio.input._run_pipeline()

    assert len(state["stt"].received) == 2
    assert turn.stt_has_uncommitted_audio is True


@pytest.mark.asyncio
async def test_auto_turn_from_speech_energy_starts_after_two_loud_chunks():
    chunks = [_make_loud_chunk(), _make_loud_chunk()]
    transport = _FakeTransport(chunks=chunks)
    audio, state = make_audio(
        transport=transport,
        auto_turn_from_stt_final=True,
        is_stt_active=False,
    )
    started: list[bool] = []

    async def _on_start_turn(*args, **kwargs):
        started.append(True)

    state["tm"].start_turn = _on_start_turn

    await audio.input._run_pipeline()

    assert started == [True]
    assert audio.input._auto_turn_speech_frames == 0


@pytest.mark.asyncio
async def test_reset_speech_detection_zeroes_counter():
    audio, _ = make_audio()
    audio.input._auto_turn_speech_frames = 5
    audio.input.reset_speech_detection()
    assert audio.input._auto_turn_speech_frames == 0


@pytest.mark.asyncio
async def test_start_and_stop_ingress_cancels_task():
    ingress_started = asyncio.Event()
    never_released = asyncio.Event()

    # Transport that never yields so the loop blocks until cancelled.
    class _StalledTransport(_FakeTransport):
        async def receive_audio(self) -> AsyncIterator[AudioChunk]:
            ingress_started.set()
            await never_released.wait()
            if False:
                yield None

    journal = InMemoryRingBuffer(capacity=64)
    audio, state = make_audio(transport=_StalledTransport(), journal=journal)
    task = audio.input.start()
    assert audio.input.task is task
    assert task in state["runtime_scope"].tasks("audio_ingress_pipeline")
    await asyncio.wait_for(ingress_started.wait(), timeout=1.0)
    await audio.input.stop()
    assert audio.input.task is None
    assert task.cancelled() or task.done()
    assert not state["runtime_scope"].tasks("audio_ingress_pipeline")
    records = [
        record
        for record in journal.read()
        if record.data.get("task_name") == "audio_ingress_pipeline"
    ]
    assert [record.name for record in records] == ["task_scheduled", "task_completed"]


@pytest.mark.asyncio
async def test_stop_ingress_from_ingress_task_detaches_scope():
    journal = InMemoryRingBuffer(capacity=64)
    audio, state = make_audio(
        transport=_FakeTransport(chunks=[_make_chunk()]),
        journal=journal,
    )

    async def _stop_from_audio_in(_event: AudioIn) -> None:
        await audio.input.stop()

    state["bus"].subscribe(AudioIn, _stop_from_audio_in)

    task = audio.input.start()
    await task

    assert audio.input.task is None
    assert not state["runtime_scope"].tasks("audio_ingress_pipeline")
    records = [
        record
        for record in journal.read()
        if record.data.get("task_name") == "audio_ingress_pipeline"
    ]
    assert [record.name for record in records] == ["task_scheduled", "task_completed"]


@pytest.mark.asyncio
async def test_per_chunk_error_is_skipped_and_pipeline_survives():
    chunks = [_make_chunk(byte_value=i + 1) for i in range(3)]
    transport = _FakeTransport(chunks=chunks)
    turn = TurnContext(turn_id="t1", cancel_token=CancelToken())
    audio, state = make_audio(
        transport=transport,
        is_stt_active=True,
        current_turn=turn,
    )

    # Fail STT execute on the second chunk only.
    calls = {"n": 0}
    original_send = state["stt"].send_audio

    async def _flaky_send(chunk):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("transient STT glitch")
        await original_send(chunk)

    state["stt"].send_audio = _flaky_send

    await audio.input._run_pipeline()

    # One bad frame surfaced as an Error, but the other two were delivered
    # and the loop ran to completion (transport exhausted, not torn down).
    errors = [evt for evt in state["emitted"] if isinstance(evt, Error)]
    assert len(errors) == 1
    assert len(state["stt"].received) == 2
    assert state["running"] is False  # finally marks stopped on natural exit


@pytest.mark.asyncio
async def test_sustained_chunk_errors_tear_down_session():
    threshold = _MAX_CONSECUTIVE_CHUNK_ERRORS
    chunks = [_make_chunk() for _ in range(threshold + 5)]
    transport = _FakeTransport(chunks=chunks)
    turn = TurnContext(turn_id="t1", cancel_token=CancelToken())
    audio, state = make_audio(
        transport=transport,
        is_stt_active=True,
        current_turn=turn,
    )

    async def _always_fail(chunk):
        raise RuntimeError("backend down")

    state["stt"].send_audio = _always_fail

    await audio.input._run_pipeline()

    errors = [evt for evt in state["emitted"] if isinstance(evt, Error)]
    # Exactly one Error per failed frame, including the threshold frame that
    # tears the session down: the fatal frame surfaces a single Error (no
    # duplicate from the outer handler), so the count is the threshold, not
    # threshold + 1.
    assert len(errors) == threshold
    # The session is torn down once the threshold is hit.
    assert state["running"] is False


@pytest.mark.asyncio
async def test_batch_stt_buffer_cap_does_not_tear_down_session():
    """A long-talking caller hitting the batch buffer cap keeps the call alive.

    Regression for PR #167: the batch buffer cap used to raise a per-chunk
    ``ValueError`` for every frame past the cap. Driving STT continuously
    (as a long-talking caller does) then accumulated consecutive per-chunk
    errors and tripped ``_MAX_CONSECUTIVE_CHUNK_ERRORS``, tearing down the
    whole live call. The cap now finalizes the current utterance gracefully
    instead, so no Error is surfaced and the pipeline survives.
    """
    from unittest.mock import AsyncMock, MagicMock

    import httpx

    from easycat.stt.openai import OpenAISTT, OpenAISTTConfig

    # Mock OpenAI streaming transcription so the early finalize stays offline.
    class _MockStreamResponse:
        request = httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self):
            body = 'data: {"text": "partial", "is_final": true}\ndata: [DONE]\n'
            yield body.encode("utf-8")

    class _MockStreamCtx:
        async def __aenter__(self):
            return _MockStreamResponse()

        async def __aexit__(self, *exc):
            return None

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.stream = MagicMock(return_value=_MockStreamCtx())
    mock_client.aclose = AsyncMock()

    # Tiny caps so a handful of normal frames trips the buffer cap repeatedly.
    provider = OpenAISTT(
        OpenAISTTConfig(
            api_key="test-key",
            max_audio_chunk_bytes=10_000,
            max_audio_buffer_bytes=512,
            http_client=mock_client,
        )
    )
    await provider.start_stream()

    threshold = _MAX_CONSECUTIVE_CHUNK_ERRORS
    # Each chunk is 320 bytes, so two chunks already exceed the 512-byte cap;
    # send well past the consecutive-error threshold to prove no streak forms.
    chunks = [_make_chunk(n_samples=160) for _ in range(threshold + 10)]
    transport = _FakeTransport(chunks=chunks)
    turn = TurnContext(turn_id="t1", cancel_token=CancelToken())
    audio, state = make_audio(
        transport=transport,
        is_stt_active=True,
        current_turn=turn,
        stt=provider,
    )

    await audio.input._run_pipeline()

    # The cap was hit many times but never surfaced as a pipeline Error, so
    # the consecutive-error counter never tripped the teardown sentinel.
    errors = [evt for evt in state["emitted"] if isinstance(evt, Error)]
    assert errors == []
    # The pipeline ran to natural transport exhaustion (running flips to False
    # only in the finally block on normal exit), not a forced teardown — and
    # the buffered utterances were finalized via the transcription path.
    assert mock_client.stream.call_count >= 1


async def test_failing_transport_iterator_is_reported_and_ends_the_input():
    class _BrokenInput(_FakeTransport):
        async def receive_audio(self):
            yield _make_chunk()
            raise ConnectionError("socket read failed")

    audio, state = make_audio(transport=_BrokenInput())

    await audio.input._run_pipeline()

    errors = [event for event in state["emitted"] if isinstance(event, Error)]
    assert [(event.stage, str(event.exception)) for event in errors] == [
        (ErrorStage.PIPELINE, "socket read failed")
    ]
    assert state["running"] is False


async def test_ingress_reports_one_span_and_its_bytes_and_frames(monkeypatch):
    tracer, meter = _FakeTracer(), _FakeMeter()
    monkeypatch.setattr(telemetry, "_get_tracer", lambda: tracer)
    monkeypatch.setattr(telemetry, "_get_meter", lambda: meter)
    monkeypatch.setattr(telemetry, "_COUNTERS", {})
    chunks = [_make_chunk(n_samples=160), _make_chunk(n_samples=80)]
    audio, _ = make_audio(transport=_FakeTransport(chunks=chunks), is_stt_active=True)

    await audio.input._run_pipeline()

    spans = [name for name, _ in tracer.started if name == "easycat.transport.receive"]
    assert len(spans) == 2
    totals = {
        name: [value for value, _ in counter.adds] for name, counter in meter.counters.items()
    }
    assert totals["easycat.audio.bytes.total"] == [320, 160]
    assert totals["easycat.audio.frames.total"] == [1, 1]
