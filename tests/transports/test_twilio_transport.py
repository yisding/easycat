"""What a Twilio call says and hears: audio, key presses, marks and lost messages."""

from __future__ import annotations

import asyncio
import base64
import json
import logging

import pytest
import websockets

from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, AudioChunk
from easycat.audio.g711 import pcm16_to_mulaw
from easycat.events import (
    DTMF,
    CallAnswered,
    CallEnded,
    Event,
    EventBus,
    PlaybackMarkAck,
    TransportDegraded,
)
from easycat.transports._twilio_messages import (
    _DEGRADED_TWILIO_SEQUENCE_GAP,
    _DEGRADED_TWILIO_TIMESTAMP_GAP,
)
from easycat.transports.base import ServerTransportBase
from easycat.transports.twilio import (
    TwilioConnectionTransport,
    TwilioTransport,
    TwilioTransportConfig,
)

from ._phone_sockets import (
    PhoneSocket,
    twilio_connected,
    twilio_dtmf,
    twilio_mark,
    twilio_media,
    twilio_start,
    twilio_stop,
)
from ._webrtc_fakes import _UsesPytestTcpPortFactory
from .conftest import make_chunk


def test_twilio_transport_defaults_to_loopback() -> None:
    assert TwilioTransportConfig().host == "127.0.0.1"


async def test_twilio_transport_rejects_unauthenticated_public_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected = False

    async def _connect(_self: ServerTransportBase) -> None:
        nonlocal connected
        connected = True

    monkeypatch.setattr(ServerTransportBase, "connect", _connect)
    transport = TwilioTransport(TwilioTransportConfig(host="0.0.0.0"))

    with pytest.raises(ValueError, match="stream_token_validator"):
        await transport.connect()
    assert connected is False


@pytest.mark.parametrize(
    "config",
    [
        TwilioTransportConfig(
            host="0.0.0.0",
            stream_token_validator=lambda _context: True,
        ),
        TwilioTransportConfig(host="0.0.0.0", unsafe_allow_no_auth=True),
    ],
)
async def test_twilio_transport_allows_explicitly_guarded_public_bind(
    config: TwilioTransportConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connected = False

    async def _connect(_self: ServerTransportBase) -> None:
        nonlocal connected
        connected = True

    monkeypatch.setattr(ServerTransportBase, "connect", _connect)

    await TwilioTransport(config).connect()
    assert connected is True


class TestKeyPresses:
    async def test_server_transport_uses_shared_dtmf_parser(self) -> None:
        event_bus = EventBus()
        digits: list[str] = []
        event_bus.subscribe(DTMF, lambda event: digits.append(event.digit))
        transport = TwilioTransport(event_bus=event_bus)

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(twilio_dtmf("a", stream_sid="STREAM1"))
        await transport._handle_message(twilio_dtmf("X", stream_sid="STREAM1"))
        await transport._handle_message(
            json.dumps(
                {
                    "event": "dtmf",
                    "streamSid": "STREAM1",
                    "dtmf": {"digit": "12"},
                }
            )
        )

        assert digits == ["A"]


class TestTwoCallsOnOneEventBus:
    async def test_builtin_events_stay_with_their_owning_session(self) -> None:
        event_bus = EventBus()
        left_events: list[Event] = []
        right_events: list[Event] = []

        def collect_left(event: Event) -> None:
            if event.session_id == "session-left":
                left_events.append(event)

        def collect_right(event: Event) -> None:
            if event.session_id == "session-right":
                right_events.append(event)

        event_bus.subscribe(Event, collect_left)
        event_bus.subscribe(Event, collect_right)
        left = TwilioConnectionTransport(PhoneSocket(), event_bus=event_bus)
        right = TwilioConnectionTransport(PhoneSocket(), event_bus=event_bus)
        left.set_session_id("session-left")
        right.set_session_id("session-right")

        async def emit_lifecycle(
            transport: TwilioConnectionTransport,
            *,
            stream_sid: str,
            call_sid: str,
        ) -> None:
            await transport._handle_message(twilio_start(stream_sid, call_sid))
            await transport._handle_message(twilio_mark("mark-1", stream_sid))
            await transport._handle_message(twilio_dtmf("5", stream_sid))
            transport._emit_degraded("test-session-correlation")
            await transport._drain_emit_tasks()
            await transport._handle_message(twilio_stop(stream_sid))

        await emit_lifecycle(left, stream_sid="STREAM-LEFT", call_sid="CALL-LEFT")
        await emit_lifecycle(right, stream_sid="STREAM-RIGHT", call_sid="CALL-RIGHT")

        expected_types = {
            CallAnswered,
            PlaybackMarkAck,
            DTMF,
            TransportDegraded,
            CallEnded,
        }
        assert {type(event) for event in left_events} == expected_types
        assert {type(event) for event in right_events} == expected_types
        assert len(left_events) == len(expected_types)
        assert len(right_events) == len(expected_types)
        assert all(event.session_id == "session-left" for event in left_events)
        assert all(event.session_id == "session-right" for event in right_events)


class TestLostMessages:
    async def test_server_transport_emits_sequence_and_timestamp_gap_diagnostics(
        self,
    ) -> None:
        event_bus = EventBus()
        degraded: list[TransportDegraded] = []
        event_bus.subscribe(TransportDegraded, lambda event: degraded.append(event))
        transport = TwilioTransport(event_bus=event_bus)
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="3",
                timestamp="0",
            )
        )
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="4",
                timestamp="60",
            )
        )
        await transport._drain_emit_tasks()

        assert [event.reason for event in degraded] == [
            _DEGRADED_TWILIO_SEQUENCE_GAP,
            _DEGRADED_TWILIO_TIMESTAMP_GAP,
        ]
        assert degraded[0].provider == "telephony"
        assert "expected sequenceNumber 2, got 3" in degraded[0].detail
        assert "expected media timestamp 20ms, got 60ms" in degraded[1].detail

    async def test_malformed_media_metadata_breaks_gap_tracking_continuity(
        self,
    ) -> None:
        event_bus = EventBus()
        degraded: list[TransportDegraded] = []
        event_bus.subscribe(TransportDegraded, lambda event: degraded.append(event))
        transport = TwilioTransport(event_bus=event_bus)
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="2",
                timestamp="0",
            )
        )
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="",
                timestamp="",
            )
        )
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="4",
                timestamp="40",
            )
        )
        await transport._drain_emit_tasks()

        assert degraded == []

    async def test_boolean_media_metadata_breaks_gap_tracking_continuity(self) -> None:
        event_bus = EventBus()
        degraded: list[TransportDegraded] = []
        event_bus.subscribe(TransportDegraded, lambda event: degraded.append(event))
        transport = TwilioTransport(event_bus=event_bus)
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="2",
                timestamp="0",
            )
        )
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number=True,  # type: ignore[arg-type]
                timestamp=True,  # type: ignore[arg-type]
            )
        )
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                "STREAM1",
                sequence_number="4",
                timestamp="40",
            )
        )
        await transport._drain_emit_tasks()

        assert degraded == []


class TestMalformedMessages:
    @pytest.mark.parametrize(
        "raw",
        ["{", "[]", json.dumps({"event": []}), '{"event":' + "9" * 5000 + "}"],
    )
    async def test_router_ignores_malformed_messages(self, raw: str) -> None:
        transport = TwilioTransport(event_bus=EventBus())

        await transport._handle_message(raw)

        assert transport.stream_sid is None
        assert transport.call_sid is None

    async def test_router_ignores_mark_with_non_string_name(self) -> None:
        event_bus = EventBus()
        marks: list[str] = []
        event_bus.subscribe(PlaybackMarkAck, lambda event: marks.append(event.mark_name))
        transport = TwilioTransport(event_bus=event_bus)
        await transport._handle_message(twilio_start("STREAM1", "CALL1"))

        await transport._handle_message(
            json.dumps(
                {
                    "event": "mark",
                    "streamSid": "STREAM1",
                    "mark": {"name": ["invalid"]},
                }
            )
        )

        assert marks == []

    async def test_server_transport_logs_connected_and_unknown_events(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        transport = TwilioTransport(event_bus=EventBus())
        with caplog.at_level(logging.DEBUG, logger="easycat.transports"):
            await transport._handle_message(twilio_connected())
            await transport._handle_message(json.dumps({"event": "bogus"}))
        assert "Twilio connected event" in caplog.text
        assert "Unknown Twilio event" in caplog.text


@pytest.mark.integration_socket
class TestTwilioTransport(_UsesPytestTcpPortFactory):
    """Tests for TwilioTransport with mocked Twilio messages."""

    def test_audio_contract_declares_distinct_tts_preference(self):
        transport = TwilioTransport(TwilioTransportConfig())

        assert transport.audio_format == PCM16_MONO_16K
        assert transport.preferred_tts_output_format == PCM16_MONO_8K

    async def test_connect_disconnect(self):
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)

        await transport.connect()
        assert transport.is_connected
        await transport.disconnect()
        assert not transport.is_connected

    async def test_receive_audio_from_twilio(self):
        """Twilio media messages produce PCM16 audio chunks."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        received: list[AudioChunk] = []

        async def collect():
            async for chunk in transport.receive_audio():
                received.append(chunk)
                if len(received) >= 1:
                    break

        collect_task = asyncio.create_task(collect())

        # Simulate Twilio client.
        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start())

            # Create some mulaw audio (160 samples = 20ms at 8kHz).
            pcm_silence = bytes(320)  # 160 samples * 2 bytes
            mulaw_data = pcm16_to_mulaw(pcm_silence, source_rate=8000)
            for _ in range(4):
                await ws.send(twilio_media(mulaw_data))

            await asyncio.wait_for(collect_task, timeout=2.0)

        await transport.disconnect()
        assert len(received) == 1
        assert received[0].format.sample_rate == 16000

    async def test_invalid_base64_media_is_skipped_and_the_stream_goes_on(self, caplog):
        transport = TwilioConnectionTransport(PhoneSocket())
        await transport._handle_message(twilio_start())
        bad = json.loads(twilio_media(b""))
        # Sixteen letters without the "!": only strict decoding refuses it.
        bad["media"]["payload"] = "not!valid!base64!ab"

        await transport._handle_message(json.dumps(bad))
        assert transport._in_queue.empty()
        assert "invalid base64" in caplog.text

        for _ in range(4):
            await transport._handle_message(twilio_media(b"\xff" * 160))
        assert not transport._in_queue.empty()

    async def test_unnamed_marks_are_numbered(self):
        ws = PhoneSocket()
        transport = TwilioConnectionTransport(ws)
        await transport._handle_message(twilio_start())

        names = [await transport.send_playback_mark(name) for name in (None, None, "mine", None)]

        assert names == ["mark_1", "mark_2", "mine", "mark_3"]
        assert [json.loads(message)["mark"]["name"] for message in ws.sent] == names

    async def test_audio_outside_a_stream_is_refused(self):
        ws = PhoneSocket()
        transport = TwilioConnectionTransport(ws)
        await transport.connect()
        try:
            assert await transport.send_audio(make_chunk()) is False
            await transport._handle_message(twilio_start())
            assert await transport.send_audio(make_chunk()) is True
            sent = len(ws.sent)
            await transport._handle_message(twilio_stop())
            assert await transport.send_audio(make_chunk()) is False
            assert len(ws.sent) == sent
        finally:
            await transport.disconnect()

    async def test_media_frame_guard_filters_prestart_wrong_stream_and_outbound_tracks(
        self,
    ):
        """Server transport only accepts inbound media for the active streamSid."""
        transport = TwilioTransport(TwilioTransportConfig())
        mulaw_data = pcm16_to_mulaw(bytes(320), source_rate=8000)

        await transport._handle_message(twilio_media(mulaw_data))
        assert transport._in_queue.empty()

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(
            twilio_media(mulaw_data, stream_sid="WRONG", track="inbound")
        )
        await transport._handle_message(
            twilio_media(mulaw_data, stream_sid="STREAM1", track="outbound")
        )
        await transport._handle_message(
            twilio_media(
                mulaw_data,
                stream_sid="STREAM1",
                track="outbound_track",
            )
        )
        assert transport._in_queue.empty()

        for _ in range(4):
            await transport._handle_message(
                twilio_media(mulaw_data, stream_sid="STREAM1", track="inbound")
            )
        chunk = transport._in_queue.get_nowait()
        assert chunk is not None
        assert chunk.format.sample_rate == 16000

    async def test_send_audio_to_twilio(self):
        """Audio sent via send_audio is received by Twilio as a base64 media message."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start("STREAM1"))
            await asyncio.sleep(0.1)

            assert transport.stream_sid == "STREAM1"

            # Send PCM16 audio chunk.
            chunk = make_chunk(640, sample_rate=16000)
            await transport.send_audio(chunk)

            # Receive the media message from server.
            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            msg = json.loads(raw)
            assert msg["event"] == "media"
            assert msg["streamSid"] == "STREAM1"
            # Verify the payload is valid base64 mulaw.
            payload = base64.b64decode(msg["media"]["payload"])
            assert len(payload) > 0

        await transport.disconnect()

    async def test_send_playback_mark_to_twilio(self):
        """Playback marks are sent as Twilio mark messages."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start("STREAM1"))
            await asyncio.sleep(0.1)

            mark_name = await transport.send_playback_mark("unit_mark")
            assert mark_name == "unit_mark"

            raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            msg = json.loads(raw)
            assert msg["event"] == "mark"
            assert msg["streamSid"] == "STREAM1"
            assert msg["mark"]["name"] == "unit_mark"

        await transport.disconnect()

    async def test_send_playback_mark_without_stream_raises(self):
        """Playback marks without an active stream must not report success."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        with pytest.raises(RuntimeError, match="active stream"):
            await transport.send_playback_mark("unit_mark")

        await transport.disconnect()

    async def test_dtmf_emitted_to_event_bus(self):
        """DTMF messages from Twilio are emitted as DTMF events."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        event_bus = EventBus()
        transport = TwilioTransport(config, event_bus=event_bus)

        digits_received: list[str] = []
        event_bus.subscribe(DTMF, lambda e: digits_received.append(e.digit))

        await transport.connect()

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start())
            await ws.send(twilio_dtmf("5"))
            await ws.send(twilio_dtmf("#"))
            await asyncio.sleep(0.1)

        await transport.disconnect()
        assert digits_received == ["5", "#"]

    async def test_mark_ack_emitted_to_event_bus(self):
        """Twilio mark messages are emitted as PlaybackMarkAck events."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        event_bus = EventBus()
        transport = TwilioTransport(config, event_bus=event_bus)

        marks_received: list[str] = []
        event_bus.subscribe(PlaybackMarkAck, lambda e: marks_received.append(e.mark_name))

        await transport.connect()

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start())
            await ws.send(twilio_mark("mark_1"))
            await ws.send(twilio_mark("mark_2"))
            await asyncio.sleep(0.1)

        await transport.disconnect()
        assert marks_received == ["mark_1", "mark_2"]

    async def test_control_events_ignore_wrong_stream_sid(self):
        """stop/mark/dtmf are scoped to the active Twilio streamSid."""
        event_bus = EventBus()
        transport = TwilioTransport(event_bus=event_bus)
        digits_received: list[str] = []
        marks_received: list[str] = []
        event_bus.subscribe(DTMF, lambda e: digits_received.append(e.digit))
        event_bus.subscribe(PlaybackMarkAck, lambda e: marks_received.append(e.mark_name))

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))
        await transport._handle_message(twilio_dtmf("5", stream_sid="WRONG"))
        await transport._handle_message(twilio_mark("mark_1", stream_sid="WRONG"))
        await transport._handle_message(twilio_stop(stream_sid="WRONG"))

        assert digits_received == []
        assert marks_received == []
        assert transport.stream_sid == "STREAM1"
        assert transport.call_sid == "CALL1"

        await transport._handle_message(twilio_dtmf("6", stream_sid="STREAM1"))
        await transport._handle_message(twilio_mark("mark_2", stream_sid="STREAM1"))
        await transport._handle_message(twilio_stop(stream_sid="STREAM1"))

        assert digits_received == ["6"]
        assert marks_received == ["mark_2"]
        assert transport.stream_sid is None
        assert transport.call_sid is None

    async def test_stream_metadata(self):
        """stream_sid and call_sid are set from the start message."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start("MY_STREAM", "MY_CALL"))
            await asyncio.sleep(0.1)

            assert transport.stream_sid == "MY_STREAM"
            assert transport.call_sid == "MY_CALL"

        await transport.disconnect()

    async def test_stop_message(self):
        """Twilio stop message ends the receive_audio iterator."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        chunks: list[AudioChunk] = []

        async def collect():
            async for chunk in transport.receive_audio():
                chunks.append(chunk)

        collect_task = asyncio.create_task(collect())

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await ws.send(twilio_start())
            await ws.send(twilio_stop())

        # Client disconnected — collect should end.
        await asyncio.wait_for(collect_task, timeout=2.0)

        await transport.disconnect()

    async def test_wait_for_client_waits_for_new_twilio_connection_after_disconnect(
        self,
    ):
        """wait_for_client should clear after Twilio socket disconnects."""
        port = self._unused_port()
        config = TwilioTransportConfig(host="127.0.0.1", port=port)
        transport = TwilioTransport(config)
        await transport.connect()

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(twilio_connected())
            await transport.wait_for_client(timeout=1.0)
            assert transport.has_client

        await asyncio.sleep(0.05)
        assert not transport.has_client

        with pytest.raises(asyncio.TimeoutError):
            await transport.wait_for_client(timeout=0.1)

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws2:
            await ws2.send(twilio_connected())
            await transport.wait_for_client(timeout=1.0)
            assert transport.has_client

        await transport.disconnect()
