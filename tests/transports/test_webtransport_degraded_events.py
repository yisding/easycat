"""WebTransport TransportDegraded emission tests."""

from __future__ import annotations

import asyncio
import struct

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import EventBus, TransportDegraded
from easycat.transports._webtransport_session import (
    _DEGRADED_BARGE_IN_RESET_FAILED,
    _DEGRADED_CONTROL_CODEC_POISONED,
    _DEGRADED_OUTBOUND_WRITER_CRASHED,
    _DEGRADED_REJECTED_STREAM_FLOOD,
    _MAX_CONTROL_FRAME_BYTES,
    _MAX_REJECTED_STREAMS,
    _TAG_CONTROL,
)
from easycat.transports.base import (
    _DEGRADED_CONTROL_DECODE_FAILED,
    _DEGRADED_EXTRA_CLIENT_REJECTED,
    _DEGRADED_INBOUND_QUEUE_FULL,
    _DEGRADED_INVALID_SAMPLE_RATE,
    _DEGRADED_OUTBOUND_QUEUE_FULL,
)
from easycat.transports.webtransport import (
    WebTransportConnectionTransport,
    WebTransportServer,
    WebTransportTransport,
    WebTransportTransportConfig,
)

from ._webtransport_helpers import (
    _audio_frame,
    _build_connection_transport,
    _DegradedRecorder,
    _FakeH3,
    _FakeQuicProtocol,
    _make_session,
)


class TestWebTransportDegradedEvents:
    """Each drop/poison/abort path must surface a ``TransportDegraded`` so
    it lands in the journal (not just the debug log)."""

    @pytest.mark.asyncio
    async def test_inbound_queue_full_emits_degraded(self) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, _out_q = _make_session(in_max=1, emit_degraded=rec)
        pcm = b"\x00\x00" * 4
        # First frame parses the inline rate header and fills the queue.
        session.handle_stream_data(stream_id=4, data=_audio_frame(pcm), ended=False)
        # Second frame has nowhere to go and must be reported as dropped.
        session.handle_stream_data(stream_id=4, data=pcm, ended=False)
        assert rec.reasons == [_DEGRADED_INBOUND_QUEUE_FULL]
        assert rec.calls[0][2] is False  # recoverable, non-fatal
        # Routes through the shared ``_enqueue_inbound_chunk`` path with the
        # canonical message shape (context="WebTransport"), not the old
        # hand-rolled "mic frame" wording.
        assert rec.calls[0][1] == f"dropped {len(pcm)}-byte WebTransport frame; inbound queue full"

    def test_rejected_stream_flood_emits_fatal(self) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, _out_q = _make_session(emit_degraded=rec)
        session.handle_stream_data(stream_id=2, data=_audio_frame(b"\x00\x00"), ended=False)
        for sid in range(_MAX_REJECTED_STREAMS + 1):
            session.handle_stream_data(
                stream_id=100 + sid, data=_audio_frame(b"\x00\x00"), ended=False
            )
        assert _DEGRADED_REJECTED_STREAM_FLOOD in rec.reasons
        flood = next(c for c in rec.calls if c[0] == _DEGRADED_REJECTED_STREAM_FLOOD)
        assert flood[2] is True  # fatal teardown

    def test_control_codec_poisoned_emits_fatal(self) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, _out_q = _make_session(emit_degraded=rec)
        oversized = struct.pack(">I", _MAX_CONTROL_FRAME_BYTES + 1) + b"X"
        session.handle_stream_data(
            stream_id=8, data=bytes([_TAG_CONTROL]) + oversized, ended=False
        )
        assert rec.reasons == [_DEGRADED_CONTROL_CODEC_POISONED]
        assert rec.calls[0][2] is True

    @pytest.mark.parametrize("body", [b"{not json", b"[1, 2]"])
    def test_a_control_frame_that_is_not_an_object_is_reported(self, body: bytes) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, _out_q = _make_session(emit_degraded=rec)
        frame = bytes([_TAG_CONTROL]) + struct.pack(">I", len(body)) + body
        session.handle_stream_data(stream_id=8, data=frame, ended=False)
        assert rec.reasons == [_DEGRADED_CONTROL_DECODE_FAILED]
        assert rec.calls[0][2] is False

    def test_an_impossible_microphone_rate_is_reported(self) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, _out_q = _make_session(emit_degraded=rec)
        session.handle_stream_data(stream_id=4, data=_audio_frame(b"", rate=3), ended=False)
        assert rec.reasons == [_DEGRADED_INVALID_SAMPLE_RATE]

    @pytest.mark.asyncio
    async def test_barge_in_reset_failure_emits_degraded(self) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, _out_q = _make_session(emit_degraded=rec)
        session._outbound_audio_stream_id = 1000

        def _boom(stream_id: int, error_code: int) -> None:
            raise RuntimeError("reset boom")

        session._quic_protocol._quic.reset_stream = _boom
        session.reset_audio_stream()
        assert rec.reasons == [_DEGRADED_BARGE_IN_RESET_FAILED]
        assert rec.calls[0][2] is False  # client may still hear TTS, but not fatal

    @pytest.mark.asyncio
    async def test_outbound_writer_crash_emits_fatal(self) -> None:
        rec = _DegradedRecorder()
        session, _h3, _in_q, out_q = _make_session(emit_degraded=rec)
        await session.start()  # "ready" goes out on the unpatched fake first

        def _boom(stream_id: int, data: bytes, end_stream: bool = False) -> None:
            raise RuntimeError("send boom")

        session._quic_protocol._quic.send_stream_data = _boom
        out_q.put_nowait(AudioChunk(data=b"\x00\x00", format=PCM16_MONO_16K))
        await asyncio.wait_for(session._on_close.wait(), timeout=1)
        await session.stop()
        crash = next(c for c in rec.calls if c[0] == _DEGRADED_OUTBOUND_WRITER_CRASHED)
        assert crash[2] is True

    @pytest.mark.asyncio
    async def test_connection_transport_emits_on_event_bus(self) -> None:
        """End-to-end through the real seam: a dropped TTS frame is published
        on the session ``EventBus`` (scheduled, not awaited) where
        :class:`SessionJournalSink` would record it."""
        transport = WebTransportConnectionTransport(
            config=WebTransportTransportConfig(outbound_max_pending=1),
            _h3=_FakeH3(),  # type: ignore[arg-type]
            _quic_protocol=_FakeQuicProtocol(),  # type: ignore[arg-type]
            _session_id=0,
        )
        received: list[TransportDegraded] = []
        bus = EventBus()
        bus.subscribe(TransportDegraded, lambda e: received.append(e))
        transport._event_bus = bus
        transport._connected = True
        chunk = AudioChunk(data=b"\x00\x00", format=PCM16_MONO_16K)
        assert await transport.send_audio(chunk) is True  # fills the 1-slot queue
        assert await transport.send_audio(chunk) is False  # dropped
        # Emission is fire-and-forget; let the scheduled bus.emit task run.
        for _ in range(3):
            await asyncio.sleep(0)
        assert [e.reason for e in received] == [_DEGRADED_OUTBOUND_QUEUE_FULL]
        assert received[0].provider == "webtransport"
        assert received[0].fatal is False

    @pytest.mark.asyncio
    async def test_single_client_transport_reports_for_its_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What the accepted client reports, and that a second one was refused, carries
        the bus and the session id of the wrapper that the session holds."""

        async def start(self: WebTransportServer) -> None:
            self._started = self._accepting_sessions = True

        monkeypatch.setattr(WebTransportServer, "start", start)
        received: list[TransportDegraded] = []
        bus = EventBus()
        bus.subscribe(TransportDegraded, received.append)
        outer = WebTransportTransport(WebTransportTransportConfig(outbound_max_pending=1))
        outer.set_event_bus(bus)
        outer.set_session_id("session-1")
        await outer.connect()
        server = outer._server
        assert server is not None
        client = _build_connection_transport()

        assert server._admit_session()
        server._dispatch_session(client)
        await outer.wait_for_client()
        assert not server._admit_session()
        client._emit_degraded("from_the_client")
        await asyncio.sleep(0.01)
        await outer.disconnect()

        assert {(event.reason, event.session_id) for event in received} == {
            (_DEGRADED_EXTRA_CLIENT_REJECTED, "session-1"),
            ("from_the_client", "session-1"),
        }
