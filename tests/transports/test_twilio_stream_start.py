"""Twilio opens a stream: its signature, its token, and the ``start`` message."""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest
from websockets.datastructures import Headers
from websockets.http11 import Request

from easycat.events import CallAnswered, EventBus
from easycat.telephony import compute_twilio_webhook_signature
from easycat.telephony.stream_tokens import (
    STREAM_TOKEN_PARAMETER,
    StreamTokenContext,
    StreamTokenStore,
)
from easycat.transports.twilio import (
    TwilioConnectionTransport,
    TwilioTransport,
    TwilioTransportConfig,
    twilio_websocket_signature_process_request,
)

from ._sockets import FakeSocket, twilio_connected, twilio_start


class _MalformedTrickleWebSocket(FakeSocket):
    async def __anext__(self) -> str:
        await asyncio.sleep(0.002)
        return "{not-json"


def test_twilio_media_handshake_validates_signature_against_public_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    auth_token = "twilio-auth"
    websocket_url = "wss://voice.example.com/media"
    signature = compute_twilio_webhook_signature(
        auth_token=auth_token,
        url=websocket_url,
        params=[],
    )
    process_request = twilio_websocket_signature_process_request(
        auth_token,
        websocket_url,
    )

    authorized = Request(
        "/media",
        Headers([("X-Twilio-Signature", signature)]),
    )
    rejected = Request(
        "/media",
        Headers([("X-Twilio-Signature", "forged")]),
    )
    duplicated = Request(
        "/media",
        Headers(
            [
                ("X-Twilio-Signature", signature),
                ("X-Twilio-Signature", signature),
            ]
        ),
    )

    assert process_request(None, authorized) is None  # type: ignore[arg-type]
    response = process_request(None, rejected)  # type: ignore[arg-type]
    assert response is not None
    assert response.status_code == 401
    duplicated_response = process_request(None, duplicated)  # type: ignore[arg-type]
    assert duplicated_response is not None
    assert duplicated_response.status_code == 401
    assert caplog.text.count("Refused a media stream: its signature does not match") == 2
    assert websocket_url in caplog.text


class TestTwilioStreamTokenValidation:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"stream_token_parameter": ""}, "stream_token_parameter must be non-empty"),
            *[
                (
                    {"stream_token_validation_timeout_s": value},
                    "stream_token_validation_timeout_s must be a positive finite number",
                )
                for value in (0, float("nan"), float("inf"), float("-inf"), True)
            ],
        ],
    )
    def test_config_rejects_invalid_token_validation_settings(
        self,
        kwargs: dict[str, object],
        message: str,
    ) -> None:
        with pytest.raises(ValueError, match=message):
            TwilioTransportConfig(**kwargs)  # type: ignore[arg-type]

    async def test_server_transport_consumes_token_and_hides_parameter(self) -> None:
        store = StreamTokenStore()
        token = store.issue()
        config = TwilioTransportConfig(stream_token_validator=store.consume_start)
        transport = TwilioTransport(config)

        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={
                    STREAM_TOKEN_PARAMETER: token,
                    "crm_account_id": "ACC-42",
                },
            )
        )

        assert transport.stream_sid == "STREAM1"
        assert transport.call_sid == "CALL1"
        assert transport.call_identity.custom_fields == {"crm_account_id": "ACC-42"}

        replay = TwilioTransport(config)
        await replay._handle_message(
            twilio_start(
                "STREAM2",
                "CALL2",
                custom_parameters={STREAM_TOKEN_PARAMETER: token},
            )
        )
        assert replay.stream_sid is None
        assert replay.call_sid is None

    async def test_connection_transport_rejects_missing_token(self) -> None:
        ws = FakeSocket()
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=lambda _context: True),
        )

        await transport._handle_message(twilio_start("STREAM1", "CALL1"))

        assert transport.stream_sid is None
        assert transport.call_sid is None
        assert ws.closed_with == (4003, "Missing or invalid stream token")

    async def test_connection_transport_accepts_valid_token(self) -> None:
        store = StreamTokenStore()
        ws = FakeSocket()
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=store.consume_start),
        )

        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: store.issue()},
            )
        )

        assert transport.stream_sid == "STREAM1"
        assert transport.call_sid == "CALL1"
        assert ws.closed_with is None

    async def test_connection_transport_rejects_start_without_stream_sid(self) -> None:
        ws = FakeSocket()
        validation_called = False

        def validator(_context: StreamTokenContext) -> bool:
            nonlocal validation_called
            validation_called = True
            return True

        message = json.loads(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )
        message.pop("streamSid")
        message["start"].pop("streamSid")
        answered: list[CallAnswered] = []
        bus = EventBus()
        bus.subscribe(CallAnswered, answered.append)
        transport = TwilioConnectionTransport(
            ws,
            event_bus=bus,
            config=TwilioTransportConfig(stream_token_validator=validator),
        )

        await transport._handle_message(json.dumps(message))

        assert not validation_called
        assert transport.stream_sid is None
        assert transport.call_sid is None
        assert answered == []
        assert ws.closed_with == (4003, "Missing streamSid")

    async def test_connection_transport_preflight_accepts_token_once(self) -> None:
        store = StreamTokenStore()
        token = store.issue()
        ws = FakeSocket(
            twilio_connected(),
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: token},
            ),
        )
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=store.consume_start),
        )

        assert await transport.wait_for_start()
        assert not store.consume(token)
        assert transport.stream_sid is None

        await transport.connect()

        assert transport.stream_sid == "STREAM1"
        assert transport.call_sid == "CALL1"
        assert ws.closed_with is None
        await transport.disconnect()

    async def test_connection_transport_preflight_rejects_start_without_stream_sid(
        self,
    ) -> None:
        validation_called = False

        def validator(_context: StreamTokenContext) -> bool:
            nonlocal validation_called
            validation_called = True
            return True

        message = json.loads(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )
        message.pop("streamSid")
        message["start"].pop("streamSid")
        ws = FakeSocket(json.dumps(message))
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=validator),
        )

        assert not await transport.wait_for_start()

        assert not validation_called
        assert transport.stream_sid is None
        assert transport.call_sid is None
        assert ws.closed_with == (4003, "Missing streamSid")

    async def test_connection_transport_preflight_rejects_invalid_token(self) -> None:
        ws = FakeSocket(twilio_start("STREAM1", "CALL1"))
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=lambda _context: False),
        )

        assert not await transport.wait_for_start()

        assert transport.stream_sid is None
        assert transport.call_sid is None
        assert ws.closed_with == (4003, "Missing or invalid stream token")

    async def test_connection_transport_preflight_times_out_and_closes(self) -> None:
        ws = FakeSocket()
        transport = TwilioConnectionTransport(ws)

        assert not await transport.wait_for_start(timeout_s=0.01)

        assert ws.closed_with == (1008, "Timed out waiting for Twilio start")
        assert not transport.is_connected

    @pytest.mark.parametrize("timeout_s", [float("nan"), float("inf")])
    async def test_connection_transport_preflight_rejects_nonfinite_timeout(
        self, timeout_s: float
    ) -> None:
        transport = TwilioConnectionTransport(FakeSocket())

        with pytest.raises(ValueError, match="timeout_s must be positive"):
            await transport.wait_for_start(timeout_s=timeout_s)

    async def test_preflight_deadline_is_not_reset_by_malformed_trickle(self) -> None:
        ws = _MalformedTrickleWebSocket()
        transport = TwilioConnectionTransport(ws)

        assert not await transport.wait_for_start(timeout_s=0.01)

        assert ws.closed_with == (1008, "Timed out waiting for Twilio start")

    async def test_context_validator_receives_start_fields_and_merges_claims(self) -> None:
        seen: list[StreamTokenContext] = []

        def validator(context: StreamTokenContext) -> dict[str, object]:
            seen.append(context)
            return {"tenant_id": "verified-tenant", "attempt": 3}

        transport = TwilioTransport(TwilioTransportConfig(stream_token_validator=validator))

        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={
                    STREAM_TOKEN_PARAMETER: "token-1",
                    "tenant_id": "spoofed-tenant",
                    "crm_account_id": "ACC-42",
                },
            )
        )

        assert transport.stream_sid == "STREAM1"
        assert transport.call_sid == "CALL1"
        assert len(seen) == 1
        assert seen[0].token == "token-1"
        assert seen[0].stream_sid == "STREAM1"
        assert seen[0].call_sid == "CALL1"
        assert seen[0].parameters[STREAM_TOKEN_PARAMETER] == "token-1"
        assert transport.call_identity.custom_fields == {
            "tenant_id": "verified-tenant",
            "crm_account_id": "ACC-42",
            "attempt": "3",
        }

    async def test_async_context_validator_is_awaited(self) -> None:
        async def validator(ctx: StreamTokenContext) -> bool:
            await asyncio.sleep(0)
            return ctx.call_sid == "CALL1"

        transport = TwilioTransport(TwilioTransportConfig(stream_token_validator=validator))

        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )

        assert transport.stream_sid == "STREAM1"
        assert transport.call_sid == "CALL1"

    async def test_rejects_conflicting_stream_sid_before_validation(self) -> None:
        ws = FakeSocket()
        called = False

        def validator(_context: StreamTokenContext) -> bool:
            nonlocal called
            called = True
            return True

        message = json.loads(
            twilio_start(
                "NESTED",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )
        message["streamSid"] = "TOP"
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=validator),
        )

        await transport._handle_message(json.dumps(message))

        assert not called
        assert transport.stream_sid is None
        assert ws.closed_with == (4003, "Conflicting streamSid")

    async def test_validator_claims_cannot_restore_reserved_token(self) -> None:
        def validator(context: StreamTokenContext) -> dict[str, str]:
            return dict(context.parameters)

        transport = TwilioTransport(TwilioTransportConfig(stream_token_validator=validator))
        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )

        assert STREAM_TOKEN_PARAMETER not in transport.call_identity.custom_fields

    async def test_async_validator_timeout_rejects_stream(self) -> None:
        async def validator(_context: StreamTokenContext) -> bool:
            await asyncio.Event().wait()
            return True

        ws = FakeSocket()
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(
                stream_token_validator=validator,
                stream_token_validation_timeout_s=0.01,
            ),
        )

        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )

        assert transport.stream_sid is None
        assert ws.closed_with == (4003, "Missing or invalid stream token")

    async def test_sync_validator_timeout_rejects_without_blocking_event_loop(self) -> None:
        release = threading.Event()

        def validator(_context: StreamTokenContext) -> bool:
            release.wait(timeout=0.2)
            return True

        ws = FakeSocket()
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(
                stream_token_validator=validator,
                stream_token_validation_timeout_s=0.01,
            ),
        )
        started = time.monotonic()
        try:
            await transport._handle_message(
                twilio_start(
                    "STREAM1",
                    "CALL1",
                    custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
                )
            )
        finally:
            release.set()

        assert time.monotonic() - started < 0.15
        assert transport.stream_sid is None
        assert ws.closed_with == (4003, "Missing or invalid stream token")

    async def test_raising_validator_rejects_stream(self) -> None:
        def validator(_context: StreamTokenContext) -> bool:
            raise RuntimeError("validator unavailable")

        ws = FakeSocket()
        transport = TwilioConnectionTransport(
            ws,
            config=TwilioTransportConfig(stream_token_validator=validator),
        )

        await transport._handle_message(
            twilio_start(
                "STREAM1",
                "CALL1",
                custom_parameters={STREAM_TOKEN_PARAMETER: "token-1"},
            )
        )

        assert transport.stream_sid is None
        assert ws.closed_with == (4003, "Missing or invalid stream token")
