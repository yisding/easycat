"""The echo canceller hears the tones, and no record may keep them under PII redaction."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from easycat.audio.convert import resample
from easycat.audio.dtmf_tones import render_dtmf_pcm16
from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, AudioChunk
from easycat.events import AudioOut
from easycat.journal import InMemoryRingBuffer
from easycat.journal.artifacts import InMemoryArtifactStore
from tests.session._tones import (
    WAIT_S,
    GuardTransport,
    RecordingAEC,
    RecordingTransport,
    ReportingTransport,
    tone_session,
)


async def test_aec_receives_tone_reference_at_the_near_end_rate() -> None:
    aec = RecordingAEC()
    inbound = [AudioChunk(data=bytes(640), format=PCM16_MONO_16K)]
    transport = RecordingTransport(inbound=inbound)
    async with tone_session(transport, echo_canceller=aec) as session:
        await asyncio.wait_for(transport.inbound_consumed.wait(), WAIT_S)
        await asyncio.sleep(0.01)
        playback = await session.play_dtmf_tones("4")

    rendered = render_dtmf_pcm16("4")
    assert aec.references
    assert {ref.format.sample_rate for ref in aec.references} == {16000}
    reference_ms = sum(ref.duration_ms for ref in aec.references)
    assert reference_ms == pytest.approx(playback.duration_ms, abs=len(aec.references))
    assert len(rendered) == playback.duration_ms * 16


class _RateLatchingAEC(RecordingAEC):
    """Pins its rate to the first stream it sees, like LiveKitAEC."""

    def __init__(self) -> None:
        super().__init__()
        self.rate: int | None = None
        self.processed: list[AudioChunk] = []

    def _check(self, chunk: AudioChunk) -> None:
        if self.rate is None:
            self.rate = chunk.format.sample_rate
        elif chunk.format.sample_rate != self.rate:
            raise ValueError("near/far sample-rate mismatch")

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        self._check(chunk)
        self.processed.append(chunk)
        return chunk

    def feed_reference(self, chunk: AudioChunk) -> None:
        self._check(chunk)
        super().feed_reference(chunk)


async def test_tone_before_first_mic_frame_does_not_pin_the_aec_rate() -> None:
    """With no near-end rate yet, the tone reference is skipped, not fed at 8 kHz."""
    aec = _RateLatchingAEC()
    transport = RecordingTransport()
    async with tone_session(transport, echo_canceller=aec) as session:
        await session.play_dtmf_tones("4")
        assert aec.references == []
        assert aec.rate is None
        await session._audio_input._process_chunk(
            AudioChunk(data=bytes(640), format=PCM16_MONO_16K)
        )
        assert aec.rate == 16000
        await session.play_dtmf_tones("4")
    assert aec.processed
    assert aec.references
    assert {ref.format.sample_rate for ref in aec.references} == {16000}


@pytest.mark.parametrize("redaction", ["secrets", "pii"])
async def test_audio_out_has_no_turn_and_is_masked_under_pii(redaction: str) -> None:
    transport = RecordingTransport()
    store = InMemoryArtifactStore()
    journal = InMemoryRingBuffer()
    received: list[AudioOut] = []
    session = tone_session(
        transport,
        journal=journal,
        artifact_store=store,
        journal_redaction=redaction,
    )
    session.on(AudioOut, received.append)
    captured = b""
    async with session:
        await session.start_turn()
        assert session._turn is not None
        await session.play_dtmf_tones("0")
        # Read the verbose transport captures before stop() closes the store.
        for record in journal.read():
            data = record.data or {}
            if record.name == "stage_complete" and data.get("stage") == "transport":
                blob = store.get(record.output_ref) if record.output_ref else None
                captured += blob or b""

    tone_pcm = render_dtmf_pcm16("0")
    assert received
    assert all(event.turn_id is None for event in received)
    assert all(event.session_id == session.session_id for event in received)
    out_pcm = b"".join(event.chunk.data for event in received)
    assert len(out_pcm) == len(tone_pcm)
    # The wire always carries the real tones.
    assert transport.tone_pcm() == tone_pcm

    assert len(captured) == len(tone_pcm)
    if redaction == "pii":
        assert out_pcm == bytes(len(tone_pcm))
        assert captured == bytes(len(tone_pcm))
    else:
        assert out_pcm == tone_pcm
        assert captured == tone_pcm


async def test_journal_records_sent_and_completed_without_digits() -> None:
    transport = GuardTransport()
    journal = InMemoryRingBuffer()
    async with tone_session(transport, journal=journal) as session:
        playback = await session.play_dtmf_tones("9731#")
        transport.ack()
        assert await playback.wait(WAIT_S) == "played"
        await asyncio.sleep(0)

    records = {record.name: record for record in journal.read()}
    sent = records["dtmf_tones_sent"]
    completed = records["dtmf_tones_completed"]
    assert sent.turn_id is None
    assert sent.data == {
        "tone_count": 5,
        "duration_ms": playback.duration_ms,
        "mark_name": "easycat_dtmf_1",
        "transport_kind": sent.data["transport_kind"],
        "fence": True,
    }
    assert completed.data == {"mark_name": "easycat_dtmf_1", "outcome": "played"}
    for record in journal.read():
        data = record.data or {}
        assert "digits" not in data
        assert "9731#" not in data.values()
        if record.name.startswith("dtmf_"):
            assert "9731" not in repr(data)


async def test_reporting_transport_keeps_tones_out_of_the_turn_and_masks_them() -> None:
    transport = ReportingTransport()
    received: list[AudioOut] = []
    session = tone_session(transport, journal_redaction="pii")
    transport.bus = session.event_bus
    session.on(AudioOut, received.append)
    async with session:
        await session.start_turn()
        turn = session._turn
        assert turn is not None
        bytes_before = turn.audio_bytes_sent
        await session.play_dtmf_tones("0")
        await asyncio.sleep(0)
        assert turn.audio_bytes_sent == bytes_before

    tone_pcm = render_dtmf_pcm16("0")
    assert received
    assert all(event.turn_id is None for event in received)
    out_pcm = b"".join(event.chunk.data for event in received)
    assert out_pcm == bytes(len(tone_pcm))
    assert transport.tone_pcm() == tone_pcm


class _DrainingTransport(ReportingTransport):
    """Reporting transport with an AEC reference drain queue.

    ``flag_frames=False`` mimics LocalTransport, whose playout callback
    reslices audio into bare bytes, so drained frames lose the tone flag.
    """

    def __init__(self, *, flag_frames: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._flag_frames = flag_frames
        self.reference_queue: list[AudioChunk] = []

    async def send_audio(self, chunk: AudioChunk) -> bool:
        accepted = await super().send_audio(chunk)
        flag = self._flag_frames and getattr(chunk, "_easycat_dtmf_tone", False) is True
        self.reference_queue.append(
            AudioChunk(data=chunk.data, format=chunk.format, _easycat_dtmf_tone=flag)
        )
        return accepted

    def drain_aec_reference_frames(self) -> list[AudioChunk]:
        frames, self.reference_queue = self.reference_queue, []
        return frames


@pytest.mark.parametrize("flag_frames", [True, False], ids=["webrtc-like", "local-like"])
@pytest.mark.parametrize("redaction", ["pii", "secrets"])
async def test_drained_aec_reference_capture_is_masked_under_pii(
    flag_frames: bool, redaction: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Journal every drained frame, not the decimated one-per-second sample.
    monkeypatch.setattr("easycat.session._echo_reference._CAPTURE_EVERY_N_FRAMES", 1)
    aec = RecordingAEC()
    transport = _DrainingTransport(flag_frames=flag_frames)
    session = tone_session(
        transport,
        echo_canceller=aec,
        artifact_store=InMemoryArtifactStore(),
        capture_aec_reference=True,
        journal_redaction=redaction,
    )
    transport.bus = session.event_bus
    captured: list[AudioChunk] = []
    async with session:

        async def _record(chunk: AudioChunk, *_args: Any) -> None:
            captured.append(chunk)

        session._echo_reference._audio_stage.record_reference = _record  # type: ignore[method-assign]
        await session.play_dtmf_tones("5")
        tone_frames = list(transport.reference_queue)
        await session._echo_reference.feed_played(None)

    tone_pcm = render_dtmf_pcm16("5")
    # The canceller always receives the real far-end tones.
    assert b"".join(ref.data for ref in aec.references) == tone_pcm
    assert tone_frames and captured
    for chunk in captured:
        if redaction == "pii":
            assert chunk.data == bytes(len(chunk.data))
        else:
            assert chunk.data in {frame.data for frame in tone_frames}
    if redaction != "pii":
        assert any(chunk.data != bytes(len(chunk.data)) for chunk in captured)


async def test_local_flagged_reference_stays_masked_after_the_mask_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-frame tone flag masks a capture drained after the 1 s time window."""
    np = pytest.importorskip("numpy")
    from easycat.transports.local import LocalTransport, LocalTransportConfig

    # Journal every drained frame, not the decimated one-per-second sample.
    monkeypatch.setattr("easycat.session._echo_reference._CAPTURE_EVERY_N_FRAMES", 1)
    aec = RecordingAEC()
    transport = LocalTransport(LocalTransportConfig(output_preroll_frames=0))
    session = tone_session(
        transport,
        echo_canceller=aec,
        artifact_store=InMemoryArtifactStore(),
        capture_aec_reference=True,
        journal_redaction="pii",
    )
    captured: list[AudioChunk] = []

    async def _record(chunk: AudioChunk, *_args: Any) -> None:
        captured.append(chunk)

    session._echo_reference._audio_stage.record_reference = _record  # type: ignore[method-assign]
    transport._connected = True
    transport.drain_aec_reference_frames()  # the first drain arms capture
    fmt = transport.audio_format
    tone_pcm = resample(render_dtmf_pcm16("5"), PCM16_MONO_8K.sample_rate, fmt.sample_rate)
    frame_samples = transport._frame_samples
    frame_bytes = frame_samples * fmt.frame_size
    tone_pcm = tone_pcm[: len(tone_pcm) - len(tone_pcm) % frame_bytes]
    # Tagged as the session tags tone frames, played out by the speaker callback.
    await transport.send_audio(AudioChunk(data=tone_pcm, format=fmt, _easycat_dtmf_tone=True))
    for _ in range(len(tone_pcm) // frame_bytes):
        outdata = np.zeros((frame_samples, 1), dtype=np.float32)
        transport._output_callback(np, outdata, frame_samples, None, None)

    # The burst and its 1 s masking tail are over: only the flag can mask.
    loop = asyncio.get_running_loop()
    session._echo_reference._tones_audible_until = loop.time() - 1.0
    assert session._echo_reference._tone_bursts_sending == 0
    await session._echo_reference.feed_played(None)

    assert loop.time() >= session._echo_reference._tones_audible_until
    assert captured and all(chunk.data == bytes(len(chunk.data)) for chunk in captured)
    assert b"".join(chunk.data for chunk in captured) == bytes(len(tone_pcm))
    # The canceller always receives the real far-end tones.
    assert b"".join(ref.data for ref in aec.references) == tone_pcm
