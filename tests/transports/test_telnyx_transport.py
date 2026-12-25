"""Telnyx media-streams transport tests (offline, scripted sockets)."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.audio.g711 import _mulaw_encode
from easycat.events import (
    DTMF,
    CallAnswered,
    CallEnded,
    Event,
    EventBus,
    PlaybackMarkAck,
    TransportDegraded,
)
from easycat.telephony.stream_tokens import StreamTokenStore
from easycat.transports._telnyx_messages import _DEGRADED_TELNYX_MEDIA_GAP
from easycat.transports.telnyx import (
    _DEGRADED_TELNYX_ERROR,
    _DEGRADED_TELNYX_MEDIA_FORMAT,
    TelnyxConnectionTransport,
    TelnyxTransport,
    TelnyxTransportConfig,
)

# ── Fakes ─────────────────────────────────────────────────────────


class _DummyTelnyxWebSocket:
    def __init__(self, *, path: str | None = None) -> None:
        self.sent: list[str] = []
        self.closed_with: tuple[object, ...] | None = None
        self.request = SimpleNamespace(path=path) if path else None

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def close(self, *args: object) -> None:
        self.closed_with = args


class _ScriptedTelnyxWebSocket:
    def __init__(self, *messages: str, path: str | None = None) -> None:
        self._messages = list(messages)
        self.sent: list[str] = []
        self.closed_with: tuple[object, ...] | None = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        if path is not None:
            self.request = SimpleNamespace(path=path)

    def __aiter__(self) -> _ScriptedTelnyxWebSocket:
        return self

    async def __anext__(self) -> str:
        if self._messages:
            return self._messages.pop(0)
        self.entered.set()
        await self.release.wait()
        raise StopAsyncIteration

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def close(self, *args: object) -> None:
        self.closed_with = args
        self.release.set()


def make_telnyx_bus() -> tuple[EventBus, dict[type[Any], list[Any]]]:
    bus = EventBus()
    collected: dict[type[Any], list[Any]] = {}

    def collect(event: Any) -> None:
        collected.setdefault(type(event), []).append(event)

    bus.subscribe(Event, collect)
    return bus, collected


async def drain(transport: TelnyxTransport | TelnyxConnectionTransport) -> None:
    await transport._drain_emit_tasks()


def _start_msg(
    *,
    encoding: str = "L16",
    sample_rate: int = 16000,
    stream_id: str = "ST1",
    call_control_id: str = "CC1",
    client_state: str | None = None,
) -> str:
    start: dict[str, Any] = {
        "stream_id": stream_id,
        "call_control_id": call_control_id,
        "media_format": {
            "encoding": encoding,
            "sample_rate": sample_rate,
            "channels": 1,
        },
        "from": "+15550001111",
        "to": "+15550002222",
    }
    if client_state is not None:
        start["client_state"] = client_state
    return json.dumps({"event": "start", "start": start})


def _media_msg(
    payload: bytes,
    *,
    chunk: str = "1",
    sequence_number: str = "1",
    track: str = "inbound",
) -> str:
    return json.dumps(
        {
            "event": "media",
            "sequence_number": sequence_number,
            "media": {
                "payload": base64.b64encode(payload).decode("ascii"),
                "track": track,
                "chunk": chunk,
            },
        }
    )


def _pcm_silence(duration_ms: int, rate: int = 16000) -> bytes:
    count = rate * duration_ms // 1000
    return b"\x00\x00" * count


# ── Config ────────────────────────────────────────────────────────


class TestTelnyxTransportConfig:
    def test_defaults_are_l16_at_16k(self) -> None:
        config = TelnyxTransportConfig()

        assert config.codec == "L16"
        assert config.sampling_rate == 16000
        assert config.send_silence_when_idle is True
        assert config.preferred_tts_output_format == PCM16_MONO_16K

    def test_pcmu_derives_8k_tts_format(self) -> None:
        config = TelnyxTransportConfig(codec="PCMU", sampling_rate=8000)

        assert config.preferred_tts_output_format.sample_rate == 8000

    @pytest.mark.parametrize(
        ("codec", "rate"),
        [("OPUS", 48000), ("PCMU", 16000), ("L16", 12345)],
    )
    def test_rejects_invalid_codec_combinations(self, codec: str, rate: int) -> None:
        with pytest.raises(ValueError):
            TelnyxTransportConfig(codec=codec, sampling_rate=rate)  # type: ignore[arg-type]

    def test_rejects_bad_token_timeout(self) -> None:
        with pytest.raises(ValueError, match="positive finite"):
            TelnyxTransportConfig(stream_token_validation_timeout_s=0)


# ── Start-frame negotiation ───────────────────────────────────────


@pytest.mark.asyncio
async def test_start_negotiates_l16_passthrough() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = _DummyTelnyxWebSocket()

    await transport._handle_message(_start_msg(encoding="L16", sample_rate=16000))

    assert transport.stream_id == "ST1"
    assert transport.call_control_id == "CC1"
    assert transport.call_identity is not None
    assert transport.call_identity.caller_number == "+15550001111"


@pytest.mark.asyncio
async def test_start_negotiates_pcmu_fallback() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = _DummyTelnyxWebSocket()

    await transport._handle_message(_start_msg(encoding="PCMU", sample_rate=8000))

    assert transport._negotiated_encoding == "PCMU"
    assert transport._negotiated_sample_rate == 8000


@pytest.mark.asyncio
async def test_unsupported_encoding_degrades_fatal_and_closes() -> None:
    bus, collected = make_telnyx_bus()
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = ws

    await transport._handle_message(_start_msg(encoding="OPUS"))
    await drain(transport)

    assert ws.closed_with == (4003, "Unsupported media format")
    degraded = collected.get(TransportDegraded, [])
    assert any(event.reason == _DEGRADED_TELNYX_MEDIA_FORMAT and event.fatal for event in degraded)


@pytest.mark.asyncio
@pytest.mark.parametrize("sample_rate", [-16000, 3, 12345, 10**9])
async def test_unsupported_l16_sample_rate_degrades_fatal_and_closes(sample_rate: int) -> None:
    bus, collected = make_telnyx_bus()
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = ws

    await transport._handle_message(_start_msg(encoding="L16", sample_rate=sample_rate))
    await drain(transport)

    assert ws.closed_with == (4003, "Unsupported media format")
    assert transport.stream_id is None
    assert transport._negotiated_sample_rate == 16000
    degraded = collected.get(TransportDegraded, [])
    assert any(event.reason == _DEGRADED_TELNYX_MEDIA_FORMAT and event.fatal for event in degraded)


@pytest.mark.asyncio
@pytest.mark.parametrize(("sample_rate", "expected"), [(0, 16000), (8000, 8000), (48000, 48000)])
async def test_supported_l16_sample_rates_are_accepted(sample_rate: int, expected: int) -> None:
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = ws

    await transport._handle_message(_start_msg(encoding="L16", sample_rate=sample_rate))

    assert ws.closed_with is None
    assert transport.stream_id == "ST1"
    assert transport._negotiated_sample_rate == expected


@pytest.mark.asyncio
async def test_start_without_stream_id_is_rejected() -> None:
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = ws

    message = json.dumps({"event": "start", "start": {"call_control_id": "CC1"}})
    await transport._handle_message(message)

    assert ws.closed_with == (4003, "Missing stream_id")


# ── Media decoding ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_l16_media_enqueues_internal_pcm16() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg())

    pcm = _pcm_silence(20)
    await transport._handle_message(_media_msg(pcm))

    chunk = transport._in_queue.get_nowait()
    assert isinstance(chunk, AudioChunk)
    assert chunk.format.sample_rate == 16000


@pytest.mark.asyncio
async def test_pcmu_start_media_is_decoded_and_resampled() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg(encoding="PCMU"))

    mulaw = _mulaw_encode(_pcm_silence(20, rate=8000))
    await transport._handle_message(_media_msg(mulaw, sequence_number="2"))

    chunk = transport._in_queue.get_nowait()
    assert len(chunk.data) >= len(mulaw) * 2


@pytest.mark.asyncio
async def test_outbound_track_frames_are_dropped() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg())

    await transport._handle_message(_media_msg(_pcm_silence(20), track="outbound"))

    assert transport._in_queue.empty()


# ── Lost audio ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_skipped_media_chunk_is_reported() -> None:
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg())

    await transport._handle_message(_media_msg(_pcm_silence(20), chunk="1"))
    await transport._handle_message(_media_msg(_pcm_silence(20), chunk="4"))
    await drain(transport)

    degraded = collected.get(TransportDegraded, [])
    assert [(e.reason, e.detail, e.fatal) for e in degraded] == [
        (_DEGRADED_TELNYX_MEDIA_GAP, "expected media chunk 2, got 4", False)
    ]


@pytest.mark.asyncio
async def test_a_key_press_or_a_skipped_sequence_number_is_not_lost_audio() -> None:
    """Telnyx says that ``sequence_number`` can skip, so only ``chunk`` counts."""
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg())

    await transport._handle_message(_media_msg(_pcm_silence(20), chunk="1", sequence_number="2"))
    await transport._handle_message(
        json.dumps({"event": "dtmf", "sequence_number": "3", "dtmf": {"digit": "5"}})
    )
    await transport._handle_message(_media_msg(_pcm_silence(20), chunk="2", sequence_number="9"))
    await drain(transport)

    assert TransportDegraded not in collected


@pytest.mark.asyncio
async def test_the_stream_id_may_stand_beside_the_event() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = _DummyTelnyxWebSocket()
    message = json.loads(_start_msg())
    message["stream_id"] = message["start"].pop("stream_id")

    await transport._handle_message(json.dumps(message))

    assert transport._stream_id == "ST1"


# ── DTMF ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dtmf_digit_emits_neutral_event() -> None:
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg())

    await transport._handle_message(json.dumps({"event": "dtmf", "dtmf": {"digit": "5"}}))

    digits = [event.digit for event in collected.get(DTMF, [])]
    assert digits == ["5"]


# ── Marks and clear semantics ─────────────────────────────────────


@pytest.mark.asyncio
async def test_mark_ack_and_expire_on_clear() -> None:
    bus, collected = make_telnyx_bus()
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = ws
    transport._stream_id = "ST1"

    await transport.send_playback_mark("m1")
    assert ws.sent[-1] == json.dumps({"event": "mark", "mark": {"name": "m1"}})
    assert "m1" in transport._pending_marks

    # A late ack clears the pending ledger.
    await transport._handle_message(json.dumps({"event": "mark", "mark": {"name": "m1"}}))
    assert "m1" not in transport._pending_marks

    # clear_audio expires outstanding marks locally.
    await transport.send_playback_mark("m2")
    await transport.clear_audio()
    await drain(transport)

    assert ws.sent[-1] == json.dumps({"event": "clear", "stream_id": "ST1"})
    acked = [event.mark_name for event in collected.get(PlaybackMarkAck, [])]
    assert "m1" in acked
    assert "m2" in acked
    assert transport._pending_marks == {}


@pytest.mark.asyncio
async def test_a_mark_is_acknowledged_once() -> None:
    """Telnyx may answer before the send returns, or after a clear has retired the mark."""
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)

    class _QuickTelnyx(_DummyTelnyxWebSocket):
        async def send(self, message: str) -> None:
            await super().send(message)
            if json.loads(message)["event"] == "mark":
                await transport._handle_message(message)

    transport._ws = _QuickTelnyx()
    await transport._handle_message(_start_msg())

    await transport.send_playback_mark("quick")
    await transport.clear_audio()
    transport._ws = _DummyTelnyxWebSocket()
    await transport.send_playback_mark("late")
    await transport.clear_audio()
    await transport._handle_message(json.dumps({"event": "mark", "mark": {"name": "late"}}))
    await drain(transport)

    acks = [(event.mark_name, event.retired) for event in collected[PlaybackMarkAck]]
    assert acks == [("quick", False), ("late", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("retire_on", ["clear", "stop"])
async def test_locally_expired_marks_are_flagged_retired(retire_on: str) -> None:
    """Only a far-end ack is ``retired=False``; a local expiry is not playback proof."""
    bus, collected = make_telnyx_bus()
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = ws
    await transport._handle_message(_start_msg())

    await transport.send_playback_mark("acked")
    await transport._handle_message(json.dumps({"event": "mark", "mark": {"name": "acked"}}))
    await transport.send_playback_mark("expired")
    if retire_on == "clear":
        await transport.clear_audio()
    else:
        await transport._handle_message(json.dumps({"event": "stop"}))
    await drain(transport)

    retired = {event.mark_name: event.retired for event in collected.get(PlaybackMarkAck, [])}
    assert retired == {"acked": False, "expired": True}
    assert transport._pending_marks == {}


@pytest.mark.asyncio
async def test_negotiating_pcmu_resizes_outbound_frame_bounds() -> None:
    """A start-frame codec switch must resize send coalescing to the wire codec."""
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = ws
    transport._stream_id = "ST1"

    await transport._handle_message(_start_msg(encoding="PCMU", sample_rate=8000))

    for _ in range(10):
        sent = await transport.send_audio(
            AudioChunk(data=_pcm_silence(120, rate=8000), format=PCM16_MONO_16K)
        )
        assert sent is True

    payloads = [
        json.loads(message)["media"]["payload"] for message in ws.sent if '"media"' in message
    ]
    assert payloads
    # PCMU @ 8 kHz is 8 bytes/ms; every wire frame stays within ~100 ms (800 B)
    # even though the transport was constructed with L16-sized bounds.
    assert all(len(base64.b64decode(payload)) <= 800 for payload in payloads)


# ── Error events ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rate_limit_error_is_non_fatal() -> None:
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()
    transport._stream_id = "ST1"

    await transport._handle_message(
        json.dumps({"event": "error", "payload": {"code": 100005, "title": "rate_limit_reached"}})
    )
    await drain(transport)

    degraded = collected.get(TransportDegraded, [])
    assert len(degraded) == 1
    assert degraded[0].fatal is False


@pytest.mark.asyncio
async def test_malformed_error_is_fatal() -> None:
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()
    transport._stream_id = "ST1"

    await transport._handle_message(
        json.dumps(
            {
                "event": "error",
                "payload": {"code": 100003, "title": "malformed_frame", "detail": "bad json"},
            }
        )
    )
    await drain(transport)

    degraded = collected.get(TransportDegraded, [])
    assert len(degraded) == 1
    assert degraded[0].reason == _DEGRADED_TELNYX_ERROR
    assert degraded[0].detail == "code=100003 malformed_frame: bad json"
    assert degraded[0].fatal is True


# ── Stop / call lifecycle ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_stop_emits_call_ended_once() -> None:
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()
    await transport._handle_message(_start_msg())

    stop = json.dumps({"event": "stop", "stop": {"stream_id": "ST1"}})
    await transport._handle_message(stop)
    await transport._handle_message(stop)
    await drain(transport)

    ended = collected.get(CallEnded, [])
    assert len(ended) == 1
    assert ended[0].call_sid == "CC1"


# ── Lifecycle direction marker (gh 1157) ──────────────────────────


def _client_state(fields: dict[str, str]) -> str:
    return base64.b64encode(json.dumps(fields).encode("utf-8")).decode("ascii")


async def _lifecycle_directions(
    client_state: str | None,
) -> tuple[list[str | None], list[str | None]]:
    """Drive one start + stop and return the direction on each lifecycle event."""
    bus, collected = make_telnyx_bus()
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()

    await transport._handle_message(_start_msg(client_state=client_state))
    await transport._handle_message(json.dumps({"event": "stop", "stop": {"stream_id": "ST1"}}))
    await drain(transport)

    answered = collected.get(CallAnswered, [])
    ended = collected.get(CallEnded, [])
    assert [event.call_sid for event in answered] == ["CC1"]
    assert [event.call_sid for event in ended] == ["CC1"]
    return (
        [event.direction for event in answered],
        [event.direction for event in ended],
    )


@pytest.mark.asyncio
async def test_outbound_client_state_marks_both_lifecycle_events_outbound() -> None:
    """An outbound leg must not be labelled inbound (gh 1157).

    Both emits used to hardcode ``direction="inbound"``, so an outbound call
    whose media stream shares a bus with its ``OutboundCallStateMachine`` never
    saw its own ``CallAnswered`` / ``CallEnded`` -- both guards drop
    ``"inbound"`` -- and the machine stayed stuck in ``INITIATING``/``RINGING``.
    """
    answered, ended = await _lifecycle_directions(_client_state({"direction": "outbound"}))
    assert answered == ["outbound"]
    assert ended == ["outbound"]


@pytest.mark.asyncio
async def test_inbound_client_state_still_marks_both_lifecycle_events_inbound() -> None:
    answered, ended = await _lifecycle_directions(_client_state({"direction": "inbound"}))
    assert answered == ["inbound"]
    assert ended == ["inbound"]


@pytest.mark.asyncio
async def test_start_without_client_state_defaults_to_inbound() -> None:
    answered, ended = await _lifecycle_directions(None)
    assert answered == ["inbound"]
    assert ended == ["inbound"]


@pytest.mark.asyncio
async def test_unknown_direction_leaves_both_lifecycle_events_unmarked() -> None:
    answered, ended = await _lifecycle_directions(_client_state({"direction": "sip-refer"}))
    assert answered == [None]
    assert ended == [None]


# ── Outbound coalescing ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_audio_coalesces_into_bounded_frames() -> None:
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = ws
    transport._stream_id = "ST1"

    for _ in range(10):
        sent = await transport.send_audio(AudioChunk(data=_pcm_silence(30), format=PCM16_MONO_16K))
        assert sent is True

    payloads = [
        json.loads(message)["media"]["payload"] for message in ws.sent if '"media"' in message
    ]
    assert payloads
    # Every wire frame stays within the ~100 ms cap (3200 bytes at L16@16k).
    assert all(len(base64.b64decode(payload)) <= 3200 for payload in payloads)


@pytest.mark.asyncio
async def test_send_mark_flushes_coalesced_audio_first() -> None:
    ws = _DummyTelnyxWebSocket()
    transport = TelnyxTransport(TelnyxTransportConfig())
    transport._ws = ws
    transport._stream_id = "ST1"

    await transport.send_audio(AudioChunk(data=_pcm_silence(30), format=PCM16_MONO_16K))
    await transport.send_playback_mark("flush")

    kinds = [json.loads(message)["event"] for message in ws.sent]
    assert kinds.index("media") < kinds.index("mark")


# ── Server admission ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_server_transport_requires_validator_on_public_bind() -> None:
    transport = TelnyxTransport(TelnyxTransportConfig(host="0.0.0.0", unsafe_allow_no_auth=False))

    with pytest.raises(ValueError, match="stream_token_validator"):
        await transport.connect()


# ── Connection transport: token-bound wait_for_start ──────────────


@pytest.mark.asyncio
async def test_wait_for_start_consumes_valid_handshake_token() -> None:
    store = StreamTokenStore()
    token = store.issue()
    ws = _ScriptedTelnyxWebSocket(_start_msg(), path=f"/?EasyCatStreamToken={token}")
    config = TelnyxTransportConfig(stream_token_validator=store.consume_start)
    transport = TelnyxConnectionTransport(ws, config=config)

    accepted = await transport.wait_for_start(timeout_s=2)

    assert accepted is True
    assert transport._pending_start_message is not None

    await transport.disconnect()


@pytest.mark.asyncio
async def test_wait_for_start_rejects_invalid_or_missing_token() -> None:
    store = StreamTokenStore()
    ws = _ScriptedTelnyxWebSocket(_start_msg(), path="/?EasyCatStreamToken=bogus")
    config = TelnyxTransportConfig(stream_token_validator=store.consume_start)
    transport = TelnyxConnectionTransport(ws, config=config)

    accepted = await transport.wait_for_start(timeout_s=2)

    assert accepted is False
    assert ws.closed_with == (4003, "Missing or invalid stream token")

    await transport.disconnect()


@pytest.mark.asyncio
async def test_connect_replays_pending_start_and_streams_audio() -> None:
    store = StreamTokenStore()
    token = store.issue()
    media_frame = _media_msg(_pcm_silence(20), sequence_number="2")
    ws = _ScriptedTelnyxWebSocket(
        _start_msg(client_state=None),
        media_frame,
        path=f"/?EasyCatStreamToken={token}",
    )
    config = TelnyxTransportConfig(stream_token_validator=store.consume_start)
    transport = TelnyxConnectionTransport(ws, config=config)

    assert await transport.wait_for_start(timeout_s=2) is True
    await transport.connect()

    assert transport.is_connected
    assert transport.call_control_id == "CC1"

    await transport.send_audio(AudioChunk(data=_pcm_silence(120), format=PCM16_MONO_16K))

    await transport.disconnect()
    assert not transport.is_connected


# ── Reconnect race across the awaited CallEnded emit (gh 1103) ────


class _BlockingTelnyxWebSocket:
    """Async-iterable fake that suspends in ``__anext__`` until released."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.fail_sends = False
        self.closed_with: tuple[object, ...] | None = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    def __aiter__(self) -> _BlockingTelnyxWebSocket:
        return self

    async def __anext__(self) -> str:
        self.entered.set()
        await self.release.wait()
        raise StopAsyncIteration

    async def send(self, message: str) -> None:
        if self.fail_sends:
            import websockets

            close_frame = websockets.frames.Close(1006, "abnormal")
            raise websockets.exceptions.ConnectionClosed(close_frame, None)
        self.sent.append(message)

    async def close(self, *args: object) -> None:
        self.closed_with = args


@pytest.mark.asyncio
async def test_telnyx_replacement_survives_a_reconnect_during_the_call_ended_emit() -> None:
    """The finalizer's ownership guard must be re-checked after the emit (gh 1103).

    Same defect and same fix as the Twilio transport — both live on the single
    shared protocol mixin.
    """
    bus = EventBus()
    ended: list[str] = []
    reconnect_done = asyncio.Event()
    old_ws = _BlockingTelnyxWebSocket()
    new_ws = _BlockingTelnyxWebSocket()
    transport = TelnyxTransport(event_bus=bus)

    async def _slow_call_ended(event: CallEnded) -> None:
        ended.append(event.call_sid)
        if reconnect_done.is_set():
            return
        transport._ws = new_ws  # type: ignore[assignment]
        await transport._handle_message(_start_msg(stream_id="ST2", call_control_id="CC2"))
        reconnect_done.set()

    bus.subscribe(CallEnded, _slow_call_ended)

    old_task = asyncio.create_task(transport._handle_connection(old_ws))  # type: ignore[arg-type]
    await asyncio.wait_for(old_ws.entered.wait(), timeout=1.0)
    await transport._handle_message(_start_msg(stream_id="ST1", call_control_id="CC1"))

    old_ws.release.set()
    await asyncio.wait_for(old_task, timeout=1.0)
    await drain(transport)
    assert reconnect_done.is_set(), "the race window was not exercised"

    assert transport._ws is new_ws
    assert transport._stream_id == "ST2"
    assert transport._call_control_id == "CC2"
    assert transport._in_queue.empty(), "a phantom sentinel was enqueued"
    assert ended == ["CC1"]

    new_ws.release.set()


@pytest.mark.asyncio
async def test_telnyx_send_error_does_not_clear_a_replacement_claimed_mid_emit() -> None:
    """``_send_media_frames``' slot release has the same re-check (gh 1103)."""
    bus = EventBus()
    reconnect_done = asyncio.Event()
    old_ws = _BlockingTelnyxWebSocket()
    new_ws = _BlockingTelnyxWebSocket()
    transport = TelnyxTransport(event_bus=bus)

    async def _slow_call_ended(event: CallEnded) -> None:
        if reconnect_done.is_set():
            return
        transport._ws = new_ws  # type: ignore[assignment]
        await transport._handle_message(_start_msg(stream_id="ST2", call_control_id="CC2"))
        reconnect_done.set()

    bus.subscribe(CallEnded, _slow_call_ended)

    transport._ws = old_ws  # type: ignore[assignment]
    await transport._handle_message(_start_msg(stream_id="ST1", call_control_id="CC1"))
    old_ws.fail_sends = True

    # Enough audio to flush the outbound coalescer and reach a real send.
    for _ in range(10):
        await transport.send_audio(AudioChunk(data=_pcm_silence(120), format=PCM16_MONO_16K))
    await drain(transport)
    assert reconnect_done.is_set(), "the race window was not exercised"

    assert transport._ws is new_ws
    assert transport._stream_id == "ST2"
    assert transport.has_client is True


@pytest.mark.asyncio
async def test_telnyx_handle_stop_does_not_clear_a_replacement_claimed_mid_emit() -> None:
    """``_handle_stop``'s teardown needs the same re-check (gh 1103).

    Unlike ``_finalize_after_receive`` and the send-path error handler,
    ``_handle_stop`` -- the normal path taken when Telnyx sends an explicit
    ``stop`` event -- awaited ``_expire_pending_marks()`` and
    ``_emit_call_ended_once()`` and then unconditionally cleared
    ``stream_id``/``call_control_id``. If a new ``start`` frame legitimately
    replaces the stream while either await is suspended, the resumed
    teardown wiped the *replacement* stream's state instead of the one that
    actually stopped.
    """
    bus = EventBus()
    ended: list[str] = []
    reconnect_done = asyncio.Event()
    transport = TelnyxTransport(event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()

    async def _slow_call_ended(event: CallEnded) -> None:
        ended.append(event.call_sid)
        if reconnect_done.is_set():
            return
        await transport._handle_message(_start_msg(stream_id="ST2", call_control_id="CC2"))
        reconnect_done.set()

    bus.subscribe(CallEnded, _slow_call_ended)

    await transport._handle_message(_start_msg(stream_id="ST1", call_control_id="CC1"))
    assert transport._stream_id == "ST1"

    # ST1 is still active when this is sent, so the pre-await staleness
    # check in _handle_stop passes; the reconnect only lands later, inside
    # the awaited _expire_pending_marks()/_emit_call_ended_once().
    stop = json.dumps({"event": "stop", "stop": {"stream_id": "ST1"}})
    await transport._handle_message(stop)
    await drain(transport)
    assert reconnect_done.is_set(), "the race window was not exercised"

    assert transport._stream_id == "ST2"
    assert transport._call_control_id == "CC2"
    assert transport._in_queue.empty(), "a phantom sentinel was enqueued"
    assert ended == ["CC1"]


@pytest.mark.asyncio
async def test_telnyx_handle_stop_reports_the_stopped_call_when_marks_expire_late() -> None:
    """The ``CallEnded`` must name the stopped call, not the replacement (gh 1141).

    ``_handle_stop`` awaits ``_expire_pending_marks()`` *before* the emit, so a
    replacement ``start`` can legitimately land in that earlier await too. The
    stream-id re-check alone protected the replacement's state but not the
    emit: ``_emit_call_ended_once()`` then read the replacement's
    ``call_control_id``, losing CC1's ``CallEnded``, firing a bogus one for the
    live call, and swallowing CC2's real hangup via the once-only flag.
    """
    bus = EventBus()
    ended: list[str] = []
    reconnect_done = asyncio.Event()
    transport = TelnyxTransport(event_bus=bus)
    transport._ws = _DummyTelnyxWebSocket()  # type: ignore[assignment]

    async def _record_call_ended(event: CallEnded) -> None:
        ended.append(event.call_sid)

    async def _reconnect_on_mark_ack(event: PlaybackMarkAck) -> None:
        if reconnect_done.is_set():
            return
        await transport._handle_message(_start_msg(stream_id="ST2", call_control_id="CC2"))
        reconnect_done.set()

    bus.subscribe(CallEnded, _record_call_ended)
    bus.subscribe(PlaybackMarkAck, _reconnect_on_mark_ack)

    await transport._handle_message(_start_msg(stream_id="ST1", call_control_id="CC1"))
    transport._pending_marks["mark_1"] = None

    await transport._handle_message(json.dumps({"event": "stop", "stop": {"stream_id": "ST1"}}))
    await drain(transport)
    assert reconnect_done.is_set(), "the race window was not exercised"

    assert transport._stream_id == "ST2"
    assert transport._call_control_id == "CC2"
    assert transport._in_queue.empty(), "a phantom sentinel was enqueued"
    assert ended == ["CC1"], "CallEnded must report the call that actually stopped"
    assert transport._call_ended_emitted is False, "the replacement's hangup would be swallowed"


@pytest.mark.asyncio
async def test_telnyx_finalize_reports_the_closed_call_when_marks_expire_late() -> None:
    """``_finalize_after_receive`` claims its ``CallEnded`` early too (gh 1141).

    Mirror image of the ``_handle_stop`` case: the finalizer runs the same
    ``_expire_pending_marks()`` await ahead of the emit, so it needs the same
    up-front claim to keep reporting the call whose socket closed.
    """
    bus = EventBus()
    ended: list[str] = []
    reconnect_done = asyncio.Event()
    old_ws = _BlockingTelnyxWebSocket()
    new_ws = _BlockingTelnyxWebSocket()
    transport = TelnyxTransport(event_bus=bus)

    async def _record_call_ended(event: CallEnded) -> None:
        ended.append(event.call_sid)

    async def _reconnect_on_mark_ack(event: PlaybackMarkAck) -> None:
        if reconnect_done.is_set():
            return
        transport._ws = new_ws  # type: ignore[assignment]
        await transport._handle_message(_start_msg(stream_id="ST2", call_control_id="CC2"))
        reconnect_done.set()

    bus.subscribe(CallEnded, _record_call_ended)
    bus.subscribe(PlaybackMarkAck, _reconnect_on_mark_ack)

    old_task = asyncio.create_task(transport._handle_connection(old_ws))  # type: ignore[arg-type]
    await asyncio.wait_for(old_ws.entered.wait(), timeout=1.0)
    await transport._handle_message(_start_msg(stream_id="ST1", call_control_id="CC1"))
    transport._pending_marks["mark_1"] = None

    old_ws.release.set()
    await asyncio.wait_for(old_task, timeout=1.0)
    await drain(transport)
    assert reconnect_done.is_set(), "the race window was not exercised"

    assert transport._ws is new_ws
    assert transport._stream_id == "ST2"
    assert transport._call_control_id == "CC2"
    assert transport._in_queue.empty(), "a phantom sentinel was enqueued"
    assert ended == ["CC1"], "CallEnded must report the call whose socket closed"
    assert transport._call_ended_emitted is False, "the replacement's hangup would be swallowed"

    new_ws.release.set()
