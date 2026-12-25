"""What the bot plays reaches the echo canceller, and a failure there costs no audio."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from easycat.audio.format import PCM16_MONO_24K, AudioChunk
from easycat.cancel import CancelToken
from easycat.events import AudioOut, Error, TransportDegraded
from easycat.journal import InMemoryRingBuffer
from easycat.journal.artifacts import InMemoryArtifactStore
from easycat.journal.records import AEC_REFERENCE_FRAME_NAME, JournalRecord
from easycat.session._echo_reference import _CAPTURE_EVERY_N_FRAMES
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from tests._sessions import EchoAgent
from tests.session._audio_helpers import _FakeTransport, _make_chunk, make_audio
from tests.session._session_streaming_helpers import make_voice_session
from tests.session._tones import RecordingAEC


class _RaisingAEC(RecordingAEC):
    """Refuses every chunk, as a canceller does whose two sides differ in sample rate."""

    def feed_reference(self, chunk: AudioChunk) -> None:
        super().feed_reference(chunk)
        raise ValueError("AEC near-end and far-end sample rates must match")


async def test_aec_reference_failure_does_not_abort_delivery():
    """A feed_reference rate mismatch must not be mislabeled as a transport
    send failure, must not suppress AudioOut, and must latch off after the
    first failure rather than re-attempt (and re-log) every chunk."""
    transport = _FakeTransport()
    turn = TurnContext(turn_id="t", cancel_token=CancelToken())
    audio, state = make_audio(transport=transport, current_turn=turn, enable_aec=True)
    aec = _RaisingAEC()
    audio.echo._echo_canceller = aec
    state["running"] = False  # exit drain once the queue empties

    await audio.output._outbound_queue.put(_make_chunk(byte_value=3))
    await audio.output._outbound_queue.put(_make_chunk(byte_value=4))
    await audio.output._drain_outbound_audio()

    # Both chunks reach the transport; neither send is treated as a failure.
    assert len(transport.sent) == 2
    assert audio.output._outbound_send_failures == 0
    # AudioOut is still emitted for delivered chunks.
    audio_outs = [evt for evt in state["emitted"] if isinstance(evt, AudioOut)]
    assert len(audio_outs) == 2
    # No bus-level Error was raised about the bot's audio being dropped.
    assert not [evt for evt in state["emitted"] if isinstance(evt, Error)]
    # The reference feed latches off after the first failure.
    assert audio.echo._failed is True
    assert len(aec.references) == 1


class _DrainRefTransport(_FakeTransport):
    """Delivery-reporting transport that exposes an AEC reference drain queue.

    Mirrors LocalTransport / the WebRTC outbound source: the output callback
    accumulates far-end (speaker) frames at playback time and the session drains
    them via ``drain_aec_reference_frames()`` before the near-end mic frame.
    """

    reports_audio_delivery = True

    def __init__(self, ref_frames: list[AudioChunk]) -> None:
        super().__init__()
        self._ref_frames = ref_frames
        self.drain_calls = 0

    def drain_aec_reference_frames(self) -> list[AudioChunk]:
        self.drain_calls += 1
        if self.drain_calls > 1:
            return []
        return list(self._ref_frames)


async def test_played_audio_is_fed_before_the_next_microphone_frame():
    played = [_make_chunk(byte_value=1), _make_chunk(byte_value=3)]
    audio, state = make_audio(transport=_DrainRefTransport(played), enable_aec=True)
    audio.echo._echo_canceller = aec = RecordingAEC()
    fed_before_the_frame: list[AudioChunk] = []
    audio_stage = state["audio_stage"]
    execute = audio_stage.execute

    async def spy_execute(chunk, ctx, turn):
        fed_before_the_frame.extend(aec.references)
        return await execute(chunk, ctx, turn)

    audio_stage.execute = spy_execute

    await audio.input._process_chunk(_make_chunk())

    assert fed_before_the_frame == aec.references == played


async def test_drain_path_preserves_reference_format_instead_of_using_mic_format():
    """A typed WebRTC reference must reach AEC with its true far-end rate.

    Advanced configurations can intentionally disable TTS/transport alignment.
    Preserving 24 kHz here lets LiveKitAEC's existing 24 kHz-vs-16 kHz guard
    reject the mismatch instead of processing mislabeled PCM.
    """
    reference = AudioChunk(data=b"\x01\x02" * 240, format=PCM16_MONO_24K)
    transport = _DrainRefTransport([reference])
    audio, _ = make_audio(transport=transport, enable_aec=True)
    fed: list[AudioChunk] = []
    audio.echo._echo_canceller.feed_reference = fed.append

    await audio.input._process_chunk(_make_chunk())

    assert fed == [reference]
    assert fed[0].format == PCM16_MONO_24K


async def test_send_time_aec_reference_reports_degradation_once_to_journal():
    """Explicit AEC on a no-drain transport remains available but observable."""

    class _WebSocketLikeTransport(_FakeTransport):
        transport_kind = "websocket"

    journal = InMemoryRingBuffer(capacity=64)
    audio, state = make_audio(
        transport=_WebSocketLikeTransport(),
        enable_aec=True,
        journal=journal,
    )
    audio.output._journal_sink.subscribe()

    await audio.output._handle_audio_delivery(_make_chunk(byte_value=3), None)
    await audio.output._handle_audio_delivery(_make_chunk(byte_value=4), None)
    await state["runtime_scope"].drain("aec_reference_degraded_emit")

    degraded = [event for event in state["emitted"] if isinstance(event, TransportDegraded)]
    assert len(degraded) == 1
    assert degraded[0].provider == "websocket"
    assert degraded[0].reason == "aec_reference_degraded"
    records = [record for record in journal.read() if record.name == "transport_degraded"]
    assert len(records) == 1
    assert records[0].data["reason"] == "aec_reference_degraded"


async def test_slow_degraded_handler_does_not_stall_audio_delivery() -> None:
    class _WebSocketLikeTransport(_FakeTransport):
        transport_kind = "websocket"

    turn = TurnContext(turn_id="delivery", cancel_token=CancelToken())
    audio, state = make_audio(
        transport=_WebSocketLikeTransport(),
        enable_aec=True,
        current_turn=turn,
    )
    handler_started = asyncio.Event()
    handler_release = asyncio.Event()

    async def slow_handler(_event: TransportDegraded) -> None:
        handler_started.set()
        await handler_release.wait()

    state["bus"].subscribe(TransportDegraded, slow_handler)

    await asyncio.wait_for(
        audio.output._handle_audio_delivery(_make_chunk(byte_value=3), turn),
        timeout=0.1,
    )
    await asyncio.wait_for(handler_started.wait(), timeout=0.1)

    assert turn.audio_bytes_sent > 0
    assert state["runtime_scope"].tasks("aec_reference_degraded_emit")

    handler_release.set()
    await state["runtime_scope"].drain("aec_reference_degraded_emit")


# ── Capture ──────────────────────────────────────────────────────


@asynccontextmanager
async def _capturing_session(
    transport: _FakeTransport | None = None, **parts: object
) -> AsyncIterator[tuple[Session, InMemoryArtifactStore]]:
    store = InMemoryArtifactStore()
    async with make_voice_session(
        EchoAgent(),
        transport=transport or _FakeTransport(),
        journal=InMemoryRingBuffer(capacity=2048, artifact_store=store),
        artifact_store=store,
        **parts,
    ) as session:
        yield session, store


def _captures(session: Session) -> list[JournalRecord]:
    assert session.journal is not None
    return [record for record in session.journal.read() if record.name == AEC_REFERENCE_FRAME_NAME]


@pytest.mark.parametrize("capture", [False, True])
async def test_the_reference_is_captured_only_when_asked(capture: bool) -> None:
    aec = RecordingAEC()
    async with _capturing_session(echo_canceller=aec, capture_aec_reference=capture) as (
        session,
        store,
    ):
        await session.synthesize_bypass("Hello")
        await session.await_playout()

        [fed] = aec.references
        captures = _captures(session)
        if capture:
            [record] = captures
            assert record.output_ref is not None
            assert store.get(record.output_ref) == fed.data
            assert record.data["stage"] == "audio"
            assert record.data["audio_bytes"] == len(fed.data)
        else:
            assert captures == []


async def test_one_frame_in_fifty_is_captured() -> None:
    async with _capturing_session(echo_canceller=RecordingAEC(), capture_aec_reference=True) as (
        session,
        _store,
    ):
        for _ in range(_CAPTURE_EVERY_N_FRAMES + 1):
            await session._echo_reference.feed_sent(_make_chunk(), None)

        assert len(_captures(session)) == 2


async def test_a_frame_that_the_canceller_refused_is_not_captured() -> None:
    transport = _FakeTransport()
    async with _capturing_session(
        transport, echo_canceller=_RaisingAEC(), capture_aec_reference=True
    ) as (session, _store):
        await session.synthesize_bypass("Hello")
        await session.await_playout()

        assert _captures(session) == []
        assert transport.sent
