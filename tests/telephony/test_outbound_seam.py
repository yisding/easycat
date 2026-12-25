"""Tests for the OutboundCallClient seam and provider adapters."""

from __future__ import annotations

import json
import types
import unittest.mock
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from easycat.events import (
    CallAnswered,
    CallEnded,
    CallFailed,
    CallInitiated,
    EventBus,
)
from easycat.telephony.call_state import OutboundCallState, OutboundCallStateMachine
from easycat.telephony.outbound import (
    OutboundCallClient,
    OutboundCallManager,
    OutboundCallManagerState,
    TelnyxOutboundClient,
    TwilioRestOutboundClient,
    emit_telnyx_call_event,
    telnyx_dial_payload_from_create_kwargs,
)
from easycat.telephony.telnyx_webhooks import decode_client_state
from easycat.transports.telnyx import TelnyxTransport, TelnyxTransportConfig


@contextmanager
def _stub_twilio_sdk():
    """Install a minimal ``twilio.rest`` stub so offline tests can construct clients."""

    class _StubClient:
        def __init__(self, account_sid: str, auth_token: str) -> None:
            self.account_sid = account_sid
            self.auth_token = auth_token
            self.calls = SimpleNamespace(create=lambda **kwargs: SimpleNamespace(sid="CA-STUB"))

    rest_module = types.ModuleType("twilio.rest")
    rest_module.Client = _StubClient  # type: ignore[attr-defined]
    twilio_module = types.ModuleType("twilio")
    twilio_module.rest = rest_module  # type: ignore[attr-defined]
    modules = {"twilio": twilio_module, "twilio.rest": rest_module}
    with unittest.mock.patch.dict("sys.modules", modules):
        yield _StubClient


class _RecordingUpdater:
    def __init__(self, resource: _FakeCallsResource, call_sid: str) -> None:
        self._resource = resource
        self._call_sid = call_sid

    def update(self, **kwargs: Any) -> Any:
        self._resource.updates.append((self._call_sid, kwargs))
        if self._resource.update_error is not None:
            raise self._resource.update_error
        return SimpleNamespace(sid=self._call_sid)


class _FakeCallsResource:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.update_error: Exception | None = None

    def create(self, **kwargs: Any) -> Any:
        self.created.append(kwargs)
        return SimpleNamespace(sid=f"CA{len(self.created)}")

    def __call__(self, call_sid: str) -> _RecordingUpdater:
        return _RecordingUpdater(self, call_sid)


class _FakeOutboundClient:
    def __init__(self) -> None:
        self.calls = _FakeCallsResource()


class TestManagerDefaultsToTwilioClient:
    def test_default_client_is_twilio_rest_outbound_client(self) -> None:
        with _stub_twilio_sdk():
            manager = OutboundCallManager(
                EventBus(),
                from_number="+1555",
                twilio_account_sid="AC123",
                twilio_auth_token="token",
            )

        assert type(manager._client) is TwilioRestOutboundClient
        assert isinstance(manager._client, TwilioRestOutboundClient)

    def test_blank_twilio_credentials_still_raise_value_error(self) -> None:
        with (
            _stub_twilio_sdk(),
            pytest.raises(ValueError, match="twilio_account_sid and twilio_auth_token"),
        ):
            OutboundCallManager(EventBus(), from_number="+1555")

    def test_injected_client_skips_credential_requirement(self) -> None:
        client = _FakeOutboundClient()
        manager = OutboundCallManager(EventBus(), from_number="+1555", client=client)

        assert manager._client is client


class TestInjectedClientPlacement:
    @pytest.mark.asyncio
    async def test_place_call_and_hangup_drive_the_injected_client(self) -> None:
        bus = EventBus()
        client = _FakeOutboundClient()
        manager = OutboundCallManager(bus, from_number="+1999", client=client)
        manager.start()
        try:
            call_sid = await manager.place_call("+15559876543")

            assert call_sid == "CA1"
            assert client.calls.created[0]["to"] == "+15559876543"

            await manager.hangup_call(call_sid)

            assert ("CA1", {"status": "completed"}) in client.calls.updates
            assert manager.state is OutboundCallManagerState.IDLE
        finally:
            manager.stop()

    @pytest.mark.parametrize("hangup_fails", [False, True])
    async def test_an_error_does_not_name_a_provider_that_did_not_place_the_call(
        self, hangup_fails: bool
    ) -> None:
        bus = EventBus()
        client = _FakeOutboundClient()
        if hangup_fails:
            client.calls.update_error = RuntimeError("the line is busy")
        manager = OutboundCallManager(bus, from_number="+1999", client=client)
        failures: list[str] = []
        bus.subscribe(CallFailed, lambda event: failures.append(event.reason))
        bus.subscribe(CallInitiated, lambda _event: manager.stop())
        manager.start()

        with pytest.raises(RuntimeError, match="after the phone provider created call CA1"):
            await manager.place_call("+15559876543")

        (reason,) = failures
        assert "CA1" in reason
        assert "Twilio" not in reason


class TestOutboundClientCleanupLifecycle:
    async def test_manager_closes_built_telnyx_client_exactly_once(self) -> None:
        from easycat.config import (
            OutboundCallConfig,
            TelephonyConfig,
        )
        from easycat.telephony.wiring import create_telephony_helpers

        result = create_telephony_helpers(
            EventBus(),
            TelephonyConfig(
                outbound=OutboundCallConfig(
                    provider="telnyx",
                    from_number="+15550000000",
                    telnyx_api_key="key",
                    telnyx_connection_id="conn",
                    telnyx_stream_url="wss://media.example",
                ),
            ),
        )

        manager = next(
            helper for helper in result.helpers if isinstance(helper, OutboundCallManager)
        )
        client = manager._client
        assert isinstance(client, TelnyxOutboundClient)
        close_calls = 0
        real_close = TelnyxOutboundClient.close

        async def counting_close(self: TelnyxOutboundClient) -> None:
            nonlocal close_calls
            close_calls += 1
            await real_close(self)

        with unittest.mock.patch.object(
            TelnyxOutboundClient,
            "close",
            counting_close,
        ):
            for helper in reversed(result.helpers):
                helper.start()
            for helper in reversed(result.helpers):
                helper.stop()
            await manager.aclose()
            await manager.aclose()

        assert close_calls == 1

    async def test_repeated_aclose_is_safe_for_custom_client(self) -> None:
        class _ClosableClient(_FakeOutboundClient):
            def __init__(self) -> None:
                super().__init__()
                self.close_count = 0

            async def close(self) -> None:
                self.close_count += 1

        client = _ClosableClient()
        manager = OutboundCallManager(EventBus(), from_number="+1555", client=client)

        await manager.aclose()
        await manager.aclose()

        assert client.close_count == 1

    async def test_twilio_client_cleanup_is_unaffected(self) -> None:
        with _stub_twilio_sdk():
            manager = OutboundCallManager(
                EventBus(),
                from_number="+1555",
                twilio_account_sid="AC123",
                twilio_auth_token="token",
            )

            await manager.aclose()
            await manager.aclose()

            assert isinstance(manager._client, TwilioRestOutboundClient)

    def test_fake_satisfies_runtime_checkable_protocol(self) -> None:
        assert isinstance(_FakeOutboundClient(), OutboundCallClient)
        with _stub_twilio_sdk():
            assert isinstance(TwilioRestOutboundClient("AC123", "token"), OutboundCallClient)


class TestTelnyxOutboundClientRouting:
    def _make_owner_client(self, fake: _FakeTelnyxControl) -> TelnyxOutboundClient:
        return TelnyxOutboundClient(
            "key-123",
            connection_id="conn-1",
            stream_url="wss://media.example",
            webhook_url="https://example.test/telnyx",
            client_factory=lambda: fake,
        )

    @pytest.mark.asyncio
    async def test_dial_routes_to_control_client(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        response = await client.dial({"to": "+15550001111"})

        assert fake.dials == [{"to": "+15550001111"}]
        assert response == {"data": {"call_control_id": "CC-DIAL"}}
        assert fake.closed is True

    @pytest.mark.asyncio
    async def test_hangup_routes_to_control_client(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        await client.hangup("CC1")

        assert fake.hangups == ["CC1"]

    def test_calls_facade_creates_call_and_returns_sid(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        created = client.calls.create(
            to="+15550001111",
            from_="+15550002222",
            machine_detection="DetectMessageEnd",
            status_callback="https://example.test/status",
        )

        assert created.sid == "CC-DIAL"
        assert fake.dials[0]["to"] == "+15550001111"
        assert fake.dials[0]["from"] == "+15550002222"
        assert fake.dials[0]["connection_id"] == "conn-1"
        assert fake.dials[0]["answering_machine_detection"] == "greeting_end"
        assert fake.dials[0]["webhook_url"] == "https://example.test/telnyx"

    def test_calls_facade_update_maps_to_hangup(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        client.calls("CC7").update(status="completed")

        assert fake.hangups == ["CC7"]

    def test_update_with_unsupported_kwarg_raises_type_error(self) -> None:
        client = self._make_owner_client(_FakeTelnyxControl())

        with pytest.raises(TypeError, match="does not support.*twiml"):
            client.calls("CC7").update(twiml="<Response><Dial>+1555</Dial></Response>")

    def test_update_with_non_completed_status_raises_value_error(self) -> None:
        client = self._make_owner_client(_FakeTelnyxControl())

        with pytest.raises(ValueError, match="only supports status='completed'"):
            client.calls("CC7").update(status="canceled")

    def test_update_without_kwargs_defaults_to_hangup(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        client.calls("CC7").update()

        assert fake.hangups == ["CC7"]

    @pytest.mark.asyncio
    async def test_sync_create_from_async_context_raises_clear_error(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        with pytest.raises(RuntimeError, match="sync facade.*owner\\.dial"):
            client.calls.create(to="+1", from_="+2")

    @pytest.mark.asyncio
    async def test_sync_update_from_async_context_raises_clear_error(self) -> None:
        fake = _FakeTelnyxControl()
        client = self._make_owner_client(fake)

        with pytest.raises(RuntimeError, match="sync facade.*owner\\.hangup"):
            client.calls("CC7").update(status="completed")

    def test_isinstance_outbound_call_client_protocol(self) -> None:
        assert isinstance(
            TelnyxOutboundClient("key", connection_id="c", stream_url="wss://m.example"),
            OutboundCallClient,
        )


class _FakeTelnyxControl:
    def __init__(self) -> None:
        self.dials: list[dict[str, Any]] = []
        self.hangups: list[str] = []
        self.closed = False

    async def dial(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.dials.append(payload)
        return {"data": {"call_control_id": "CC-DIAL"}}

    async def hangup(self, call_control_id: str) -> dict[str, Any]:
        self.hangups.append(call_control_id)
        return {"data": {}}

    async def close(self) -> None:
        self.closed = True


class TestDialPayloadTranslation:
    def test_translates_shared_subset(self) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {
                "to": "+15550001111",
                "from_": "+15550002222",
                "url": "https://example.test/twiml",
                "machine_detection": "Enable",
                "async_amd": "true",
                "transcription": True,
            },
            connection_id="conn-9",
            stream_url="wss://media.example",
        )

        assert payload["to"] == "+15550001111"
        assert payload["from"] == "+15550002222"
        assert payload["connection_id"] == "conn-9"
        assert payload["answering_machine_detection"] == "detect"
        assert "transcription" not in payload
        assert "url" not in payload

    def test_status_callback_falls_back_for_webhook_url(self) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {"to": "+1", "from_": "+2", "status_callback": "https://cb.example"},
            connection_id="conn",
            stream_url="wss://media.example",
        )

        assert payload["webhook_url"] == "https://cb.example"

    def test_the_call_has_sound_and_says_that_we_placed_it(self) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {"to": "+1", "from_": "+2"},
            connection_id="conn",
            stream_url="wss://media.example/stream",
        )

        assert payload["stream_url"] == "wss://media.example/stream"
        assert payload["stream_track"] == "inbound_track"
        assert payload["stream_bidirectional_mode"] == "rtp"
        assert payload["stream_bidirectional_codec"] == "L16"
        assert payload["stream_bidirectional_sampling_rate"] == 16000
        assert decode_client_state(payload["client_state"]) == {"direction": "outbound"}

    def test_a_call_without_sound_is_refused(self) -> None:
        with pytest.raises(ValueError, match="has no sound"):
            telnyx_dial_payload_from_create_kwargs(
                {"to": "+1", "from_": "+2"}, connection_id="conn", stream_url=""
            )

    @pytest.mark.parametrize("amd_mode", ["DetectMessageEnd", "Enable", "Disabled"])
    def test_amd_mode_mapping(self, amd_mode: str) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {"to": "+1", "from_": "+2", "machine_detection": amd_mode},
            connection_id="conn",
            stream_url="wss://media.example",
        )

        expected = {"DetectMessageEnd": "greeting_end", "Enable": "detect", "Disabled": "disabled"}
        assert payload["answering_machine_detection"] == expected[amd_mode]

    def test_empty_connection_id_rejected(self) -> None:
        with pytest.raises(ValueError, match="connection_id"):
            telnyx_dial_payload_from_create_kwargs(
                {"to": "+1", "from_": "+2"}, connection_id="", stream_url="wss://m.example"
            )

    @pytest.mark.parametrize(
        "native_mode",
        ["premium", "detect", "detect_beep", "detect_words", "greeting_end", "disabled"],
    )
    def test_native_telnyx_amd_modes_pass_through(self, native_mode: str) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {"to": "+1", "from_": "+2", "machine_detection": native_mode},
            connection_id="conn",
            stream_url="wss://media.example",
        )

        assert payload["answering_machine_detection"] == native_mode

    @pytest.mark.parametrize(
        "native_mode",
        ["Premium", "DETECT_BEEP", "Detect_Words"],
    )
    def test_native_telnyx_amd_modes_are_case_insensitive(self, native_mode: str) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {"to": "+1", "from_": "+2", "machine_detection": native_mode},
            connection_id="conn",
            stream_url="wss://media.example",
        )

        assert payload["answering_machine_detection"] == native_mode.lower()

    def test_unknown_amd_mode_is_omitted(self) -> None:
        payload = telnyx_dial_payload_from_create_kwargs(
            {"to": "+1", "from_": "+2", "machine_detection": "not_a_real_mode"},
            connection_id="conn",
            stream_url="wss://media.example",
        )

        assert "answering_machine_detection" not in payload


class _NullTelnyxWebSocket:
    request = None

    async def send(self, message: str) -> None:
        return None

    async def close(self, *args: object) -> None:
        return None


@pytest.mark.asyncio
async def test_streamed_dial_start_frame_drives_outbound_state_machine() -> None:
    """The client_state a Dial embeds must make its media stream outbound (gh 1157).

    Telnyx echoes the Dial's ``client_state`` on the stream ``start`` frame;
    with no direction marker the leg parsed as inbound, the caller/called
    numbers were not swapped, and the ``OutboundCallStateMachine`` on the
    same bus stayed in ``INITIATING`` after the stream's ``CallAnswered``.
    """
    our_did, callee = "+15551234567", "+15557654321"
    payload = telnyx_dial_payload_from_create_kwargs(
        {"to": callee, "from_": our_did},
        connection_id="conn",
        stream_url="wss://media.example/stream",
    )
    bus = EventBus()
    lifecycle: list[Any] = []
    bus.subscribe(CallAnswered, lifecycle.append)
    bus.subscribe(CallEnded, lifecycle.append)
    machine = OutboundCallStateMachine(bus)
    machine.start()
    await bus.emit(CallInitiated(call_sid="CC1", to=callee, from_=our_did))
    transport = TelnyxTransport(TelnyxTransportConfig(), event_bus=bus)
    transport._ws = _NullTelnyxWebSocket()

    start = {
        "event": "start",
        "stream_id": "ST1",
        "start": {
            "call_control_id": "CC1",
            "from": our_did,
            "to": callee,
            "client_state": payload["client_state"],
            "media_format": {"encoding": "L16", "sample_rate": 16000, "channels": 1},
        },
    }
    await transport._handle_message(json.dumps(start))
    await transport._drain_emit_tasks()

    identity = transport.call_identity
    assert identity is not None
    assert identity.direction == "outbound"
    assert identity.caller_number == callee
    assert identity.called_number == our_did
    assert "direction" not in identity.custom_fields
    assert machine.state is OutboundCallState.CLASSIFYING

    await transport._handle_message(json.dumps({"event": "stop", "stop": {"stream_id": "ST1"}}))
    await transport._drain_emit_tasks()

    assert [(type(e), e.direction) for e in lifecycle] == [
        (CallAnswered, "outbound"),
        (CallEnded, "outbound"),
    ]
    assert machine.state is OutboundCallState.ENDED
    machine.stop()


class TestEmitTelnyxCallEvent:
    @pytest.mark.asyncio
    async def test_answered_envelope_emits_neutral_event(self) -> None:
        bus = EventBus()
        emitted: list[Any] = []
        bus.subscribe(CallAnswered, emitted.append)

        event = await emit_telnyx_call_event(
            {"event_type": "call.answered", "payload": {"call_control_id": "CC9"}},
            bus,
            session_id="session-1",
        )

        assert isinstance(event, CallAnswered)
        assert event.call_sid == "CC9"
        assert event.session_id == "session-1"
        assert len(emitted) == 1

    @pytest.mark.asyncio
    async def test_initiated_envelope_carries_parties(self) -> None:
        bus = EventBus()
        emitted: list[Any] = []
        bus.subscribe(CallInitiated, emitted.append)

        event = await emit_telnyx_call_event(
            {
                "event_type": "call.initiated",
                "payload": {"call_control_id": "CC1", "to": "+1555", "from": "+1999"},
            },
            bus,
        )

        assert isinstance(event, CallInitiated)
        assert (event.to, event.from_) == ("+1555", "+1999")

    @pytest.mark.asyncio
    async def test_unsupported_event_emits_nothing(self) -> None:
        bus = EventBus()

        event = await emit_telnyx_call_event({"event_type": "other.thing"}, bus)

        assert event is None
