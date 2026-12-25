"""Tests for the Deepgram streaming STT provider."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.task_scope import RuntimeScope
from easycat.events import Error, ErrorStage, EventBus, STTEventType
from easycat.stt.deepgram import DeepgramSTT, DeepgramSTTConfig
from tests.stt._fake_socket import FakeServer, FakeSocket, NovaSocket, ReplaySocket
from tests.stt.helpers import collect_stt_events, generate_pcm_sine, make_audio_chunks


def _deepgram_result(
    transcript: str,
    is_final: bool = False,
    confidence: float = 0.95,
    words: list[dict] | None = None,
    speech_final: bool | None = None,
    from_finalize: bool | None = None,
) -> str:
    """Create a Deepgram-format Results message."""
    alt: dict = {"transcript": transcript, "confidence": confidence}
    if words:
        alt["words"] = words
    payload: dict[str, object] = {
        "type": "Results",
        "channel": {"alternatives": [alt]},
        "is_final": is_final,
    }
    if speech_final is not None:
        payload["speech_final"] = speech_final
    if from_finalize is not None:
        payload["from_finalize"] = from_finalize
    return json.dumps(payload)


def _deepgram_turn_info(
    transcript: str,
    *,
    event: str = "Update",
    end_of_turn_confidence: float | None = None,
) -> str:
    payload: dict[str, object] = {
        "type": "TurnInfo",
        "event": event,
        "transcript": transcript,
    }
    if end_of_turn_confidence is not None:
        payload["end_of_turn_confidence"] = end_of_turn_confidence
    return json.dumps(payload)


def _make_deepgram_stt(
    messages: list[str | bytes] | None = None,
    *,
    event_bus=None,
    model: str = "nova-2",
) -> tuple[DeepgramSTT, ReplaySocket]:
    """Create a DeepgramSTT with a mocked WebSocket."""
    ws = ReplaySocket(messages or [])

    async def mock_connect(url: str, **kwargs) -> ReplaySocket:
        return ws

    config = DeepgramSTTConfig(
        api_key="test-key",
        model=model,
        # The canned sockets never acknowledge a Finalize.
        final_transcript_timeout_s=0.02,
        ws_connect=mock_connect,
        event_bus=event_bus,
    )
    return DeepgramSTT(config), ws


# ── Basic streaming ──────────────────────────────────────────────


async def test_deepgram_receives_partial_and_final():
    messages = [
        _deepgram_result("hel", is_final=False),
        _deepgram_result("hello world", is_final=True),
    ]
    stt, _ws = _make_deepgram_stt(messages)

    pcm = generate_pcm_sine(duration_ms=200)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 2
    assert events[0].type == STTEventType.PARTIAL
    assert events[0].text == "hel"
    assert events[1].type == STTEventType.FINAL
    assert events[1].text == "hello world"


async def test_deepgram_sends_audio_bytes():
    stt, ws = _make_deepgram_stt([])

    pcm = generate_pcm_sine(duration_ms=200)
    chunks = make_audio_chunks(pcm, chunk_duration_ms=100)

    await stt.start_stream()
    for c in chunks:
        await stt.send_audio(c)
    await stt.end_stream()

    # Audio chunks should have been sent as raw bytes
    audio_sent = [s for s in ws.sent if isinstance(s, bytes)]
    assert len(audio_sent) == len(chunks)


async def test_deepgram_resamples_mismatched_rate_instead_of_raising():
    # Deepgram is configured for 16 kHz but receives 48 kHz audio. It should
    # resample down to its configured rate rather than raising a ValueError,
    # matching the realtime providers' contract.
    from easycat.audio.format import AudioChunk, AudioFormat

    stt, ws = _make_deepgram_stt([])
    stt._config.sample_rate = 16000

    pcm_48k = generate_pcm_sine(duration_ms=100, sample_rate=48000)
    chunk = AudioChunk(
        data=pcm_48k,
        format=AudioFormat(sample_rate=48000, channels=1, sample_width=2),
    )

    await stt.start_stream()
    await stt.send_audio(chunk)
    await stt.end_stream()

    audio_sent = [s for s in ws.sent if isinstance(s, bytes)]
    assert audio_sent
    # Resampled 48k -> 16k should be roughly one third the byte count.
    assert sum(map(len, audio_sent)) < len(pcm_48k)
    assert sum(map(len, audio_sent)) == len(pcm_48k) // 3


async def test_deepgram_flux_sends_close_stream():
    stt, ws = _make_deepgram_stt([], model="flux-general-en")

    await stt.start_stream()
    await stt.end_stream()

    # Should have sent a CloseStream JSON message
    json_sent = [s for s in ws.sent if isinstance(s, str)]
    assert any('"CloseStream"' in s for s in json_sent)


# ── Confidence and metadata ──────────────────────────────────────


async def test_deepgram_includes_confidence():
    messages = [_deepgram_result("test", is_final=True, confidence=0.98)]
    stt, _ = _make_deepgram_stt(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert events[0].confidence == 0.98


async def test_deepgram_includes_language():
    messages = [_deepgram_result("test", is_final=True)]
    ws = ReplaySocket(messages)

    async def mock_connect(url, **kwargs):
        return ws

    config = DeepgramSTTConfig(
        api_key="k", language="fr", final_transcript_timeout_s=0.02, ws_connect=mock_connect
    )
    stt = DeepgramSTT(config)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert events[0].language == "fr"


async def test_deepgram_includes_word_timestamps():
    words = [
        {"word": "hello", "start": 0.0, "end": 0.3},
        {"word": "world", "start": 0.4, "end": 0.7},
    ]
    messages = [_deepgram_result("hello world", is_final=True, words=words)]
    stt, _ = _make_deepgram_stt(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert events[0].word_timestamps is not None
    assert len(events[0].word_timestamps) == 2
    assert events[0].word_timestamps[0].word == "hello"
    assert events[0].word_timestamps[1].end == 0.7


# ── Ignores non-transcript messages ─────────────────────────────


async def test_deepgram_ignores_non_results_messages():
    messages = [
        json.dumps({"type": "Metadata", "request_id": "abc"}),
        _deepgram_result("hello", is_final=True),
    ]
    stt, _ = _make_deepgram_stt(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 1
    assert events[0].text == "hello"


async def test_deepgram_ignores_binary_and_malformed_json_messages():
    messages = [
        b"\x00\x01",
        "{not json",
        _deepgram_result("hello", is_final=True),
    ]
    stt, _ = _make_deepgram_stt(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 1
    assert events[0].text == "hello"


async def test_deepgram_ignores_empty_transcript():
    messages = [_deepgram_result("", is_final=False)]
    stt, _ = _make_deepgram_stt(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 0


# ── URL building ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "field",
    ("keepalive_interval_s", "warmup_timeout_s", "final_transcript_timeout_s"),
)
@pytest.mark.parametrize("value", (0.0, -1.0, float("inf"), float("nan"), True))
def test_deepgram_rejects_invalid_persistent_timing(field: str, value: float):
    with pytest.raises(ValueError, match=field):
        DeepgramSTTConfig(**{field: value})


def test_deepgram_build_url():
    config = DeepgramSTTConfig(
        api_key="k",
        model="nova-2",
        language="en",
        punctuate=True,
        interim_results=True,
    )
    stt = DeepgramSTT(config)
    url = stt._build_url()

    assert "model=nova-2" in url
    assert "language=en" in url
    assert "punctuate=true" in url
    assert "interim_results=true" in url


def test_deepgram_build_url_advertises_mono_wire_payload():
    stt = DeepgramSTT(DeepgramSTTConfig(api_key="k"))

    assert "channels=1" in stt._build_url()


def test_deepgram_flux_build_url_uses_v2_without_the_v1_settings():
    config = DeepgramSTTConfig(
        api_key="k",
        model="flux-general-en",
        language="en",
        base_url="wss://api.deepgram.com/v1/listen",
    )
    stt = DeepgramSTT(config)
    url = stt._build_url()

    assert url.startswith("wss://api.deepgram.com/v2/listen?")
    assert "model=flux-general-en" in url
    assert "language=" not in url
    assert "interim_results=" not in url
    assert "punctuate=" not in url


# ── Multiple streams ─────────────────────────────────────────────


async def test_flux_close_does_not_reconnect_or_stall():
    """The server closes the socket after ``CloseStream``, and that is not a lost connection.

    A reconnect here would make the caller wait five seconds at the end of every turn.
    """
    server = FakeServer(
        FakeSocket(
            _deepgram_turn_info("hello", event="EndOfTurn"),
            answer=lambda message: (
                [{"type": "Metadata"}] if message == {"type": "CloseStream"} else []
            ),
        )
    )
    errors: list[Error] = []
    bus = EventBus()
    bus.subscribe(Error, errors.append)

    stt = DeepgramSTT(
        DeepgramSTTConfig(
            api_key="k",
            model="flux-general-en",
            ws_connect=server,
            event_bus=bus,
        )
    )

    events = await asyncio.wait_for(
        collect_stt_events(stt, make_audio_chunks(generate_pcm_sine(duration_ms=100))),
        timeout=2,
    )

    assert [e.text for e in events] == ["hello"]
    assert len(server.urls) == 1, "the expected close is no reason to connect again"
    assert errors == [], f"no provider error is warranted here: {errors}"


async def test_flux_close_records_an_abnormal_server_death():
    def lose_the_connection(message: object) -> list[Any]:
        if message == {"type": "CloseStream"}:
            socket.drop()
        return []

    socket = FakeSocket(
        _deepgram_turn_info("hello", event="EndOfTurn"), answer=lose_the_connection
    )
    server = FakeServer(socket)

    stt = DeepgramSTT(DeepgramSTTConfig(api_key="k", model="flux-general-en", ws_connect=server))
    await stt.start_stream()
    connection = stt._ws
    assert connection is not None
    for chunk in make_audio_chunks(generate_pcm_sine(duration_ms=100)):
        await stt.send_audio(chunk)
    await asyncio.wait_for(stt.end_stream(), timeout=2)
    await stt.close()

    assert len(server.urls) == 1
    assert connection.died_abnormally
    assert connection.reconnect_exhaustion_reason == "peer closed abnormally during end-of-stream"


async def test_deepgram_warmup_timeout_retries_on_first_stream():
    connect_count = 0
    first_connect_started = asyncio.Event()
    working = NovaSocket()

    async def mock_connect(url, **kwargs):
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            first_connect_started.set()
            await asyncio.Event().wait()
        return working

    stt = DeepgramSTT(
        DeepgramSTTConfig(
            api_key="k",
            warmup_timeout_s=0.01,
            ws_connect=mock_connect,
        )
    )

    warmup_task = asyncio.create_task(stt.warmup())
    await first_connect_started.wait()
    # Queue the first real stream behind warmup. Failed warmup cleanup must
    # finish under the lifecycle lock before this stream creates its socket.
    start_task = asyncio.create_task(stt.start_stream())
    await asyncio.wait_for(warmup_task, timeout=0.1)
    await asyncio.wait_for(start_task, timeout=0.1)

    async def collect_events():
        return [event async for event in stt.events()]

    collector = asyncio.create_task(collect_events())
    await stt.send_audio(make_audio_chunks(generate_pcm_sine(duration_ms=100))[0])
    await stt.end_stream()
    events = await collector

    assert [event.text for event in events if event.type == STTEventType.FINAL] == ["turn 1"]
    assert connect_count == 2
    await stt.aclose()


async def test_deepgram_persistent_socket_sends_idle_keepalive():
    ws = NovaSocket()

    async def mock_connect(url, **kwargs):
        return ws

    stt = DeepgramSTT(
        DeepgramSTTConfig(
            api_key="k",
            keepalive_interval_s=0.01,
            ws_connect=mock_connect,
        )
    )
    root = RuntimeScope.create_root(
        name="session",
        root_id="session:test",
        supervisor=RuntimeSupervisor(capacity=1),
        survivor_capacity=1,
    )
    stt.set_runtime_scope(root, name="stt-provider-runtime")
    await stt.warmup()
    await asyncio.sleep(0.03)

    assert stt._keepalive_task in root.tasks("deepgram_keepalive")
    assert any(frame == {"type": "KeepAlive"} for frame in ws.sent)
    await stt.aclose()
    assert root.tasks("deepgram_keepalive") == ()
    await root.close()


async def test_deepgram_prewarmed_keepalive_moves_to_session_scope() -> None:
    ws = NovaSocket()

    async def mock_connect(url, **kwargs):
        return ws

    stt = DeepgramSTT(
        DeepgramSTTConfig(
            api_key="k",
            keepalive_interval_s=60.0,
            ws_connect=mock_connect,
        )
    )
    await stt.warmup()
    standalone = stt._runtime_scope
    receive = stt._receive_task
    keepalive = stt._keepalive_task
    assert standalone is not None
    assert receive is not None
    assert keepalive is not None

    root = RuntimeScope.create_root(
        name="session",
        root_id="session:prewarmed",
        supervisor=RuntimeSupervisor(capacity=1),
        survivor_capacity=1,
    )
    stt.set_runtime_scope(root, name="stt-provider-runtime")

    assert standalone.empty
    assert root.tasks("stt_receive_loop") == (receive,)
    assert root.tasks("deepgram_keepalive") == (keepalive,)

    await stt.aclose()
    await root.close()


async def test_deepgram_keepalive_cleanup_preserves_caller_cancellation() -> None:
    stt = DeepgramSTT(DeepgramSTTConfig(api_key="k"))
    child_cancelled = asyncio.Event()
    release_child = asyncio.Event()

    async def cancellation_resistant_keepalive() -> None:
        while not release_child.is_set():
            try:
                await release_child.wait()
            except asyncio.CancelledError:
                child_cancelled.set()

    scope = stt._ensure_runtime_scope()
    stt._keepalive_task = scope.create_task(
        "deepgram_keepalive",
        cancellation_resistant_keepalive(),
    )
    cancelling = asyncio.create_task(stt._cancel_keepalive())
    await child_cancelled.wait()
    cancelling.cancel()

    with pytest.raises(asyncio.CancelledError):
        await cancelling

    assert stt._keepalive_task is None
    assert scope.tasks("deepgram_keepalive")

    release_child.set()
    await stt._cancel_keepalive()
    assert scope.tasks("deepgram_keepalive") == ()


async def test_deepgram_flux_parses_turn_info_updates_and_end_of_turn():
    messages = [
        _deepgram_turn_info("hello", event="Update"),
        _deepgram_turn_info("hello world", event="EndOfTurn", end_of_turn_confidence=0.88),
    ]
    ws = ReplaySocket(messages)

    async def mock_connect(url: str, **kwargs) -> ReplaySocket:
        return ws

    stt = DeepgramSTT(
        DeepgramSTTConfig(api_key="test-key", model="flux-general-en", ws_connect=mock_connect)
    )

    pcm = generate_pcm_sine(duration_ms=200)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 2
    assert events[0].type == STTEventType.PARTIAL
    assert events[0].text == "hello"
    assert events[1].type == STTEventType.FINAL
    assert events[1].text == "hello world"
    assert events[1].confidence == 0.88


# ── Segment commit (Finalize) ────────────────────────────────────


async def test_deepgram_flux_commit_segment_returns_false():
    stt, ws = _make_deepgram_stt([], model="flux-general-en")
    await stt.start_stream()

    assert await stt.commit_segment() is False

    json_sent = [message for message in ws.sent if isinstance(message, dict)]
    assert not any(msg.get("type") == "Finalize" for msg in json_sent)

    await stt.end_stream()


# ── Errors ───────────────────────────────────────────────────────


async def test_deepgram_error_message_posted_to_event_bus():
    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, lambda e: errors.append(e))

    error_frame = json.dumps(
        {
            "type": "Error",
            "description": "Sample rate is not supported",
            "message": "invalid configuration",
        }
    )
    stt, _ = _make_deepgram_stt([error_frame], event_bus=bus)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 0
    assert len(errors) == 1
    err = errors[0]
    assert err.stage == ErrorStage.STT
    assert err.provider == "deepgram"
    # The more descriptive ``description`` field must win over the generic
    # ``message`` so the surfaced text is actionable.
    assert "Sample rate is not supported" in str(err.exception)
    assert "invalid configuration" not in str(err.exception)


# ── Live integration ─────────────────────────────────────────────


@pytest.mark.integration_live
@pytest.mark.provider_deepgram
@pytest.mark.surface_stt
async def test_live_deepgram_stt():
    """Integration test requiring DEEPGRAM_API_KEY env var."""
    import os

    api_key = os.environ.get("DEEPGRAM_API_KEY")
    if not api_key:
        pytest.skip("DEEPGRAM_API_KEY not set")

    stt = DeepgramSTT(DeepgramSTTConfig(api_key=api_key))

    pcm = generate_pcm_sine(duration_ms=500, sample_rate=16000)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))
    # Tone isn't real speech; smoke-gates auth + WebSocket handshake.
    assert isinstance(events, list)
