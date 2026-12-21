"""TwiML builders must emit well-formed XML for any input string.

XML 1.0 has no way to carry most C0 control characters (``\\x00``-``\\x08``,
``\\x0b``, ``\\x0c``, ``\\x0e``-``\\x1f``) or the noncharacters ``U+FFFE`` /
``U+FFFF``: they are illegal both raw and as character references.
``xml.sax.saxutils.escape`` / ``quoteattr`` only handle ``&``, ``<``, ``>`` and
quotes, so the TwiML helpers pass those characters straight through and return
a document a strict XML parser rejects, although each helper promises a
complete TwiML ``<Response>`` document.

The text reaching these builders is not always a developer literal: a transfer
preamble is the app-supplied ``TransferPlan.client_message`` (which can be
model-derived) and ``<Parameter>`` values are copied from webhook form fields.

Spoken text and parameter values must survive with the illegal character
stripped or replaced. For URL and identifier inputs a fix may instead reject
the value with ``ValueError``; those tests accept either outcome.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

import pytest

from easycat.session.actions import TransferCallAction, TransferPlan
from easycat.telephony.session_actions import (
    TwilioSessionActionConfig,
    TwilioSessionActionExecutor,
)
from easycat.telephony.twiml import (
    twiml_dial_number,
    twiml_gather,
    twiml_redirect,
    twiml_say_and_hangup,
)
from easycat.transports.twilio_media import twiml_connect_stream, twiml_stream

_XFAIL_REASON = (
    "TwiML builders pass XML-1.0-illegal characters through escape()/quoteattr(), "
    "producing a document that is not well-formed"
)

# One representative per class of character XML 1.0 cannot represent.
_ILLEGAL_CHARS = {
    "vertical-tab": "\x0b",
    "nul": "\x00",
    "escape": "\x1b",
    "form-feed": "\x0c",
    "noncharacter-fffe": "\ufffe",
    "noncharacter-ffff": "\uffff",
}

_illegal_char = pytest.mark.parametrize(
    "illegal", list(_ILLEGAL_CHARS.values()), ids=list(_ILLEGAL_CHARS)
)


def _parse(document: str) -> ET.Element:
    """Parse *document* the way a TwiML consumer does: as strict XML."""
    return ET.fromstring(document.encode("utf-8"))


def _spoken(document: str) -> str:
    say = _parse(document).find(".//Say")
    assert say is not None
    return say.text or ""


def _assert_message_survives(text: str) -> None:
    """The legal text on both sides of the illegal character is kept."""
    assert text.startswith("Connecting you")
    assert text.endswith("now.")


# ── Controls: what already works ─────────────────────────────────


@pytest.mark.parametrize(
    "build",
    [
        lambda text: twiml_say_and_hangup(text),
        lambda text: twiml_dial_number("+15551234567", preamble=text),
        lambda text: twiml_gather(action_url="https://example.com/gather", say_text=text),
    ],
    ids=["say_and_hangup", "dial_number_preamble", "gather_say_text"],
)
def test_markup_characters_in_spoken_text_round_trip(build: Callable[[str], str]) -> None:
    text = 'Tom & "Jerry" <support>\tline one\nline two'
    assert _spoken(build(text)) == text


def test_connect_stream_parameter_markup_round_trips() -> None:
    document = twiml_connect_stream(
        "wss://example.com/ws", parameters={"CallerName": 'A&B "Co" <x>'}
    )
    parameter = _parse(document).find(".//Parameter")
    assert parameter is not None
    assert parameter.get("value") == 'A&B "Co" <x>'


# ── XML-illegal characters ───────────────────────────────────────


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_say_and_hangup_is_well_formed_with_illegal_char(illegal: str) -> None:
    document = twiml_say_and_hangup(f"Connecting you{illegal}now.")
    _assert_message_survives(_spoken(document))


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_dial_number_preamble_is_well_formed_with_illegal_char(illegal: str) -> None:
    document = twiml_dial_number("+15551234567", preamble=f"Connecting you{illegal}now.")
    _assert_message_survives(_spoken(document))
    number = _parse(document).find(".//Number")
    assert number is not None
    assert number.text == "+15551234567"


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_gather_say_text_is_well_formed_with_illegal_char(illegal: str) -> None:
    document = twiml_gather(
        action_url="https://example.com/gather", say_text=f"Connecting you{illegal}now."
    )
    _assert_message_survives(_spoken(document))


def _well_formed_or_rejected(build: Callable[[], str]) -> ET.Element | None:
    """Return the parsed document, or ``None`` when the builder rejects the input."""
    try:
        document = build()
    except ValueError:
        return None
    return _parse(document)


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_redirect_url_is_well_formed_or_rejected_with_illegal_char(illegal: str) -> None:
    root = _well_formed_or_rejected(
        lambda: twiml_redirect(f"https://example.com/next?note=a{illegal}b")
    )
    if root is not None:
        redirect = root.find(".//Redirect")
        assert redirect is not None
        assert (redirect.text or "").startswith("https://example.com/next?note=a")


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_gather_action_url_is_well_formed_or_rejected_with_illegal_char(illegal: str) -> None:
    root = _well_formed_or_rejected(
        lambda: twiml_gather(action_url=f"https://example.com/gather?note=a{illegal}b")
    )
    if root is not None:
        gather = root.find(".//Gather")
        assert gather is not None
        assert (gather.get("action") or "").startswith("https://example.com/gather?note=a")


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_dial_number_target_is_well_formed_or_rejected_with_illegal_char(illegal: str) -> None:
    root = _well_formed_or_rejected(lambda: twiml_dial_number(f"+1555123{illegal}4567"))
    if root is not None:
        assert root.find(".//Number") is not None


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_dial_number_caller_id_is_well_formed_or_rejected_with_illegal_char(illegal: str) -> None:
    root = _well_formed_or_rejected(
        lambda: twiml_dial_number("+15551234567", caller_id=f"+1555{illegal}7654321")
    )
    if root is not None:
        assert root.find(".//Dial") is not None


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_stream_parameter_is_well_formed_with_illegal_char(illegal: str) -> None:
    document = twiml_stream(
        "wss://example.com/ws", parameters={"CallerName": f"ACME{illegal}Corp"}
    )
    parameter = _parse(document).find(".//Parameter")
    assert parameter is not None
    value = parameter.get("value") or ""
    assert value.startswith("ACME")
    assert value.endswith("Corp")


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
def test_connect_stream_parameter_is_well_formed_with_illegal_char(illegal: str) -> None:
    # ``CallerName`` is copied from the inbound webhook form by
    # ``twilio_stream_parameters_from_form``; it is caller-influenced.
    document = twiml_connect_stream(
        "wss://example.com/ws", parameters={"CallerName": f"ACME{illegal}Corp"}
    )
    parameter = _parse(document).find(".//Parameter")
    assert parameter is not None
    value = parameter.get("value") or ""
    assert value.startswith("ACME")
    assert value.endswith("Corp")


# ── End to end: the agent-driven transfer path ───────────────────


class _FakeCallUpdater:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    def update(self, **kwargs: Any) -> None:
        self.updates.append(kwargs)


class _FakeTwilioClient:
    def __init__(self) -> None:
        self.updater = _FakeCallUpdater()

    def calls(self, _sid: str) -> _FakeCallUpdater:
        return self.updater


class _FakeTransport:
    call_sid = "CA123"


class _FakeSession:
    transport = _FakeTransport()


async def _transfer_twiml(client_message: str) -> str:
    client = _FakeTwilioClient()
    executor = TwilioSessionActionExecutor(TwilioSessionActionConfig(client=client))
    action = TransferCallAction(
        target="+15551234567",
        plan=TransferPlan(client_message=client_message),
    )
    await executor.execute(_FakeSession(), action)
    return client.updater.updates[0]["twiml"]


async def test_transfer_action_sends_well_formed_twiml_for_plain_message() -> None:
    document = await _transfer_twiml("Connecting you now.")
    assert _spoken(document) == "Connecting you now."


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
@_illegal_char
async def test_transfer_action_sends_well_formed_twiml_with_illegal_char(illegal: str) -> None:
    document = await _transfer_twiml(f"Connecting you{illegal}now.")
    _assert_message_survives(_spoken(document))
