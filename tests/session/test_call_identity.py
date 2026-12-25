"""Who is on the line, from what the transport and the outbound call say."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from easycat import Session, TelephonyConfig
from easycat.events import CallInitiated, EventBus
from easycat.session._build import _connect_call
from easycat.session._types import SessionParts
from easycat.telephony.call_identity import CallIdentity
from easycat.transports.twilio import TwilioConnectionTransport
from tests._fakes import FakeTransport
from tests._sessions import make_session


def _connected(**parts: Any) -> Session:
    """A session that has its call connected, on a bus that nobody else listens to."""
    session = Session(SessionParts(runtime_mode="text_session", **parts))
    _connect_call(session, session.transport, None, session.event_bus)
    return session


async def test_the_bot_knows_whom_it_called() -> None:
    session = _connected()

    await session.event_bus.emit(
        CallInitiated(
            session_id=session.session_id,
            call_sid="CA-outbound",
            to="+15551112222",
            from_="+15559876543",
        )
    )

    assert session.call_identity == CallIdentity(
        caller_number="+15551112222",
        called_number="+15559876543",
        direction="outbound",
        call_sid="CA-outbound",
    )
    await session.stop(force=True)


async def test_a_call_the_bot_places_does_not_replace_the_inbound_caller() -> None:
    session = _connected()
    caller = CallIdentity(caller_number="+15551112222", direction="inbound", call_sid="CA-in")
    session.call_identity = caller

    await session.event_bus.emit(
        CallInitiated(call_sid="CA-transfer", to="+15553334444", from_="+15559876543")
    )

    assert session._caller_id.private_identity == caller
    await session.stop(force=True)


async def test_a_stopped_session_no_longer_listens_for_calls() -> None:
    bus = EventBus(handler_error_policy="raise")
    observed: list[CallInitiated] = []
    external = bus.subscribe(CallInitiated, observed.append)
    session = _connected(event_bus=bus, session_id="stopped-session")

    await session.stop(force=True)

    assert external.active is True
    assert bus._handlers[CallInitiated] == [observed.append]
    event = CallInitiated(call_sid="CA-other", to="+15552223333", from_="+15559876543")
    await bus.emit(event)
    assert observed == [event]
    assert session.call_identity is None


def test_a_transport_of_your_own_can_say_who_calls() -> None:
    class Phone(FakeTransport):
        def bind_identity_sink(self, sink: Any) -> None:
            self.tell_the_session = sink

    phone = Phone()
    session = make_session(phone)
    caller = CallIdentity(caller_number="+15551234567")

    phone.tell_the_session(caller)

    assert session.call_identity is caller


async def _answer(transport: TwilioConnectionTransport, **parameters: str) -> None:
    await transport._handle_start(
        {
            "streamSid": "MZ1",
            "start": {"streamSid": "MZ1", "callSid": "CA1", "customParameters": parameters},
        }
    )


@pytest.fixture
def twilio() -> TwilioConnectionTransport:
    return TwilioConnectionTransport(AsyncMock())


async def test_twilio_says_who_calls(twilio: TwilioConnectionTransport) -> None:
    session = make_session(twilio)

    await _answer(
        twilio,
        From="+15551234567",
        To="+15557654321",
        CallerName="Alice Example",
        FromCity="SAN FRANCISCO",
        FromState="CA",
        FromZip="94105",
        FromCountry="US",
        # Twilio's own names win over these.
        caller_name="Alias Name",
        from_city="ALIAS CITY",
        from_state="ZZ",
        from_zip="00000",
        from_country="ZZ",
    )

    caller = session.call_identity
    assert caller is twilio.call_identity
    assert (caller.caller_number, caller.called_number) == ("+15551234567", "+15557654321")
    assert (caller.display_name, caller.city) == ("Alice Example", "SAN FRANCISCO")
    assert (caller.state, caller.zip_code, caller.country) == ("CA", "94105", "US")
    assert caller.custom_fields == {}


async def test_the_number_of_the_caller_can_be_kept_from_the_agent(
    twilio: TwilioConnectionTransport,
) -> None:
    session = make_session(twilio, telephony=TelephonyConfig(caller_id_exposure="off"))

    await _answer(twilio, From="+15551234567", To="+15557654321")

    assert session.call_identity is None
    assert session._caller_id.private_identity is not None
    assert session._caller_id.private_identity.caller_number == "+15551234567"


async def test_what_twilio_says_completes_an_outbound_call(
    twilio: TwilioConnectionTransport,
) -> None:
    session = make_session(twilio)
    session.call_identity = CallIdentity(
        caller_number="+15551112222", called_number="+15559876543", direction="outbound"
    )

    await _answer(
        twilio,
        Direction="outbound-api",
        From="+15559876543",
        To="+15551112222",
        crm_account_id="ACC-42",
    )

    # For Twilio the bot is the caller. Here the caller is the person, in both directions.
    assert twilio.call_identity.caller_number == "+15551112222"
    assert twilio.call_identity.called_number == "+15559876543"
    assert session.call_identity == CallIdentity(
        caller_number="+15551112222",
        called_number="+15559876543",
        direction="outbound",
        call_sid="CA1",
        custom_fields={"crm_account_id": "ACC-42"},
    )
