"""The TwiML that EasyCat writes, and what Twilio's ``<Gather>`` sends back."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from easycat.telephony.stream_tokens import STREAM_TOKEN_PARAMETER
from easycat.telephony.twiml import (
    parse_gather_webhook,
    sanitize_dtmf_digits,
    twiml_dial_number,
    twiml_gather,
    twiml_hangup,
    twiml_play_digits,
    twiml_redirect,
    twiml_reject,
)
from easycat.transports.twilio import twiml_connect_stream

# ── What <Gather> sends back ────────────────────────────────────


class TestParseGatherWebhook:
    """Tests for parse_gather_webhook."""

    def test_single_digit(self) -> None:
        events = parse_gather_webhook({"Digits": "5"})
        assert len(events) == 1
        assert events[0].digit == "5"

    def test_multiple_digits(self) -> None:
        events = parse_gather_webhook({"Digits": "12345#"})
        assert len(events) == 6
        assert [e.digit for e in events] == ["1", "2", "3", "4", "5", "#"]

    def test_star_and_hash(self) -> None:
        events = parse_gather_webhook({"Digits": "*#"})
        assert len(events) == 2
        assert events[0].digit == "*"
        assert events[1].digit == "#"

    def test_empty_digits(self) -> None:
        events = parse_gather_webhook({"Digits": ""})
        assert len(events) == 0

    def test_missing_digits_field(self) -> None:
        events = parse_gather_webhook({"CallSid": "CA123"})
        assert len(events) == 0

    def test_non_string_digits(self) -> None:
        events = parse_gather_webhook({"Digits": 12345})
        assert len(events) == 0

    def test_lowercase_letters_normalized(self) -> None:
        events = parse_gather_webhook({"Digits": "abcd"})
        assert len(events) == 4
        assert [e.digit for e in events] == ["A", "B", "C", "D"]

    def test_invalid_characters_skipped(self) -> None:
        events = parse_gather_webhook({"Digits": "1x2y3"})
        assert len(events) == 3
        assert [e.digit for e in events] == ["1", "2", "3"]

    def test_typical_twilio_payload(self) -> None:
        """Simulate a realistic Twilio Gather callback."""
        payload = {
            "AccountSid": "AC123",
            "ApiVersion": "2010-04-01",
            "CallSid": "CA456",
            "CallStatus": "in-progress",
            "Called": "+15551234567",
            "Caller": "+15559876543",
            "Digits": "1928#",
            "From": "+15559876543",
            "To": "+15551234567",
        }
        events = parse_gather_webhook(payload)
        assert len(events) == 5
        assert [e.digit for e in events] == ["1", "9", "2", "8", "#"]


# ── Pressing keys ───────────────────────────────────────────────


class TestTwimlPlayDigits:
    """Tests for twiml_play_digits."""

    def test_basic_digits(self) -> None:
        result = twiml_play_digits("1234")
        assert '<Play digits="1234"/>' in result
        assert "<Response>" in result
        assert "</Response>" in result

    def test_star_and_hash(self) -> None:
        result = twiml_play_digits("*#")
        assert '<Play digits="*#"/>' in result

    def test_xml_declaration(self) -> None:
        result = twiml_play_digits("5")
        assert result.startswith('<?xml version="1.0" encoding="UTF-8"?>')

    def test_strips_non_dtmf_special_chars(self) -> None:
        # Non-DTMF characters (including XML-significant ones) are stripped
        # before rendering, so the payload cannot carry markup at all.
        result = twiml_play_digits("1&2")
        assert '<Play digits="12"/>' in result
        assert "&" not in result


class TestTwimlGather:
    """Tests for twiml_gather."""

    def test_basic_gather(self) -> None:
        result = twiml_gather(action_url="/handle-digits")
        assert "<Gather" in result
        assert 'action="/handle-digits"' in result
        assert 'timeout="5"' in result
        assert 'finishOnKey="#"' in result
        assert 'input="dtmf"' in result

    def test_with_num_digits(self) -> None:
        result = twiml_gather(action_url="/pin", num_digits=4)
        assert 'numDigits="4"' in result

    def test_with_say_prompt(self) -> None:
        result = twiml_gather(
            action_url="/digits",
            say_text="Enter your account number",
        )
        assert "<Say>Enter your account number</Say>" in result

    def test_custom_timeout(self) -> None:
        result = twiml_gather(action_url="/x", timeout=10)
        assert 'timeout="10"' in result

    def test_custom_finish_key(self) -> None:
        result = twiml_gather(action_url="/x", finish_on_key="*")
        assert 'finishOnKey="*"' in result

    def test_numeric_attrs_escape_quotes(self) -> None:
        result = twiml_gather(
            action_url="/x",
            timeout='5" method="GET',  # type: ignore[arg-type]
            num_digits='4" actionOnEmptyResult="true',  # type: ignore[arg-type]
        )
        gather = ET.fromstring(result).find("Gather")
        assert gather is not None
        assert gather.attrib == {
            "action": "/x",
            "timeout": '5" method="GET',
            "finishOnKey": "#",
            "input": "dtmf",
            "numDigits": '4" actionOnEmptyResult="true',
        }


class TestTwimlHangup:
    """Tests for twiml_hangup."""

    def test_hangup(self) -> None:
        result = twiml_hangup()
        assert "<Hangup/>" in result
        assert "<Response>" in result
        assert result.startswith('<?xml version="1.0"')


class TestTwimlReject:
    """Tests for twiml_reject."""

    def test_default_reject_reason(self) -> None:
        result = twiml_reject()
        reject = ET.fromstring(result).find("Reject")
        assert reject is not None
        assert reject.attrib == {"reason": "rejected"}

    def test_busy_reject_reason(self) -> None:
        result = twiml_reject("busy")
        reject = ET.fromstring(result).find("Reject")
        assert reject is not None
        assert reject.attrib == {"reason": "busy"}

    @pytest.mark.parametrize("reason", ["", "temporary", "Busy", 'busy" x="1'])
    def test_rejects_unsupported_reason(self, reason: str) -> None:
        with pytest.raises(ValueError, match="reason must be 'rejected' or 'busy'"):
            twiml_reject(reason)  # type: ignore[arg-type]


class TestTwimlRedirect:
    """Tests for twiml_redirect."""

    def test_redirect_url(self) -> None:
        result = twiml_redirect("https://voice.example.com/overflow?x=1&y=2")
        redirect = ET.fromstring(result).find("Redirect")
        assert redirect is not None
        assert redirect.text == "https://voice.example.com/overflow?x=1&y=2"
        assert redirect.attrib == {}

    @pytest.mark.parametrize("method", ["GET", "POST"])
    def test_redirect_method(self, method: str) -> None:
        result = twiml_redirect("/overflow", method=method)  # type: ignore[arg-type]
        redirect = ET.fromstring(result).find("Redirect")
        assert redirect is not None
        assert redirect.attrib == {"method": method}

    @pytest.mark.parametrize("url", ["", " ", "\n\t"])
    def test_rejects_blank_url(self, url: str) -> None:
        with pytest.raises(ValueError, match="url must be non-empty"):
            twiml_redirect(url)

    @pytest.mark.parametrize("method", ["", "get", "PUT", 'GET" bad="1'])
    def test_rejects_unsupported_method(self, method: str) -> None:
        with pytest.raises(ValueError, match="method must be 'GET' or 'POST'"):
            twiml_redirect("/overflow", method=method)  # type: ignore[arg-type]


# ── Digits that would not be valid TwiML ────────────────────────


class TestSanitizeDtmfDigits:
    """Tests for the centralized DTMF whitelist."""

    def test_keeps_valid_digits_and_pauses(self) -> None:
        assert sanitize_dtmf_digits("1234*#ABCDwW") == "1234*#ABCDwW"

    def test_strips_non_dtmf_text(self) -> None:
        assert sanitize_dtmf_digits("12<Play>3") == "123"

    def test_strips_letters_outside_whitelist(self) -> None:
        assert sanitize_dtmf_digits("1x2y3") == "123"

    def test_empty(self) -> None:
        assert sanitize_dtmf_digits("") == ""


class TestDtmfOutputSanitization:
    def test_play_digits_strips_injection(self) -> None:
        result = twiml_play_digits('1"/><Say>x</Say><Play digits="2')
        # Only DTMF digits survive; no injected element text leaks through.
        assert "<Say>" not in result
        assert '<Play digits="12"/>' in result

    def test_dial_number_strips_injection(self) -> None:
        result = twiml_dial_number(
            "+15551234567",
            send_digits="9<Hangup/>9",
        )
        assert "<Hangup/>" not in result
        assert 'sendDigits="99"' in result


class TestTwimlConnectStream:
    def test_twiml_connect_stream(self):
        xml = twiml_connect_stream("wss://example.com/stream")
        assert '<?xml version="1.0"' in xml
        assert "<Connect>" in xml
        assert '<Stream url="wss://example.com/stream"' in xml
        assert "track=" not in xml  # Twilio sends the caller's audio, which is all it can.
        assert "</Response>" in xml
        assert "<Parameter" not in xml

    def test_twiml_connect_stream_with_callback(self):
        xml = twiml_connect_stream(
            "wss://example.com/stream",
            status_callback_url="https://example.com/status",
        )
        assert 'statusCallback="https://example.com/status"' in xml

    def test_twiml_connect_stream_custom_parameters(self):
        xml = twiml_connect_stream(
            "wss://example.com/stream",
            parameters={"crm_account_id": "ACC-42"},
        )
        assert '<Parameter name="crm_account_id"' in xml
        assert 'value="ACC-42"' in xml
        assert '<Parameter name="From"' not in xml

    def test_twiml_connect_stream_with_stream_token(self):
        xml = twiml_connect_stream("wss://example.com/stream", stream_token="token-1")
        assert f'<Parameter name="{STREAM_TOKEN_PARAMETER}" value="token-1"/>' in xml

    def test_twiml_connect_stream_explicit_caller_id_parameters(self):
        xml = twiml_connect_stream(
            "wss://example.com/stream",
            parameters={
                "Direction": "inbound",
                "From": "+15551234567",
                "To": "+15557654321",
            },
        )
        assert '<Parameter name="Direction" value="inbound"/>' in xml
        assert '<Parameter name="From" value="+15551234567"/>' in xml
        assert '<Parameter name="To" value="+15557654321"/>' in xml
        assert "{{From}}" not in xml

    def test_twiml_connect_stream_escapes_parameter_values_once(self):
        xml = twiml_connect_stream(
            "wss://example.com/stream",
            parameters={"company": "AT&T <Gold>"},
        )
        assert '<Parameter name="company" value="AT&amp;T &lt;Gold&gt;"/>' in xml
        assert "amp;amp" not in xml
