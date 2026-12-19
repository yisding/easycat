"""Rejected or sanitized outbound DTMF digits must not be written to logs verbatim.

Outbound DTMF strings routinely carry PINs, account numbers, and card numbers
(an IVR navigator keys them in on the caller's behalf). The in-band path
(``InBandDTMFDelivery.send_dtmf``) is explicit: "Never log the digits
themselves", and ``easycat._dtmf_tones`` promises error messages never echo the
requested digits. The Twilio REST path (``DTMFDelivery.send_dtmf``) and the
shared TwiML helper ``sanitize_dtmf_digits`` still log the full input with
``%r`` at WARNING, so a one-character typo (a space or dash inside an account
number) leaks the whole secret into application logs.

The xfail tests below pin the expected privacy behavior; the controls pin the
behavior that already holds and must keep holding once fixed.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from easycat.telephony.ivr import DTMFDelivery, InBandDTMFDelivery
from easycat.telephony.twiml import (
    sanitize_dtmf_digits,
    twiml_dial_number,
    twiml_dial_send_digits,
    twiml_play_digits,
)

# A card-number-shaped secret with separators that make it invalid DTMF.
_SECRET = "4111-1111-1111-1111"
_SECRET_DIGITS = "4111111111111111"
_BUG = (
    "DTMF digits (PINs / account numbers) are logged verbatim with %r on the "
    "REST and TwiML sanitize paths"
)


def _log_text(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


def _assert_secret_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    text = _log_text(caplog)
    assert _SECRET not in text
    assert _SECRET_DIGITS not in text
    # Not even a recognizable fragment of the account number.
    assert "1111" not in text


@pytest.mark.xfail(strict=True, reason=_BUG)
async def test_rest_dtmf_delivery_rejection_does_not_log_digits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = MagicMock()
    delivery = DTMFDelivery(twilio_client=client, call_sid="CA123", inter_digit_delay=False)

    with caplog.at_level(logging.DEBUG, logger="easycat.telephony"):
        assert await delivery.send_dtmf(_SECRET) is False

    client.calls("CA123").update.assert_not_called()
    assert caplog.records, "rejection should still be logged, just without the digits"
    _assert_secret_not_logged(caplog)


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_sanitize_dtmf_digits_does_not_log_digits(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="easycat.telephony"):
        assert sanitize_dtmf_digits(_SECRET) == _SECRET_DIGITS

    assert caplog.records, "stripping should still be logged, just without the digits"
    _assert_secret_not_logged(caplog)


@pytest.mark.xfail(strict=True, reason=_BUG)
@pytest.mark.parametrize(
    "render",
    [
        pytest.param(twiml_play_digits, id="play_digits"),
        pytest.param(lambda d: twiml_dial_send_digits("+14155550100", d), id="dial_send_digits"),
        pytest.param(lambda d: twiml_dial_number("+14155550100", send_digits=d), id="dial_number"),
    ],
)
def test_twiml_digit_helpers_do_not_log_digits(
    render: object, caplog: pytest.LogCaptureFixture
) -> None:
    assert callable(render)
    with caplog.at_level(logging.DEBUG, logger="easycat.telephony"):
        twiml = render(_SECRET)

    # The sanitized digits belong in the TwiML; they just must not hit the logs.
    assert _SECRET_DIGITS in twiml
    _assert_secret_not_logged(caplog)


# ── Controls (pass today) ────────────────────────────────────────


async def test_in_band_dtmf_rejection_already_omits_digits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    delivery = InBandDTMFDelivery()

    with caplog.at_level(logging.DEBUG, logger="easycat.telephony"):
        assert await delivery.send_dtmf(_SECRET) is False

    assert "Invalid DTMF digits rejected for in-band delivery" in _log_text(caplog)
    _assert_secret_not_logged(caplog)


def test_sanitize_dtmf_digits_strips_invalid_characters() -> None:
    assert sanitize_dtmf_digits(_SECRET) == _SECRET_DIGITS
    assert sanitize_dtmf_digits("1234*#ABCDwW") == "1234*#ABCDwW"


def test_valid_digits_are_not_logged_at_all(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="easycat.telephony"):
        assert sanitize_dtmf_digits(_SECRET_DIGITS) == _SECRET_DIGITS

    assert not caplog.records
