"""``SendDTMFAction.inter_digit_delay_ms`` must honour half-second delays.

The Twilio REST and Telnyx executors spell the delay as pause markers between
the digits. Both markers are available there (``w`` = 0.5 s, ``W`` = 1 s), so
every multiple of 500 ms has an exact spelling. ``_apply_inter_digit_delay``
only ever emits ``W`` and rounds the delay to whole seconds with ``round()``,
whose ties go to the even second: 500 ms becomes 1 s, while 2500 ms becomes
2 s, shorter than requested and the same as 1500 ms.

The tests sum the pause between digits instead of matching a marker string, so
a fix may order or combine ``w`` and ``W`` as it likes.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest

from easycat._dtmf_tones import DTMF_PAUSES_MS
from easycat.session.actions import SendDTMFAction
from easycat.telephony.session_actions import (
    TelnyxSessionActionConfig,
    TelnyxSessionActionExecutor,
    TwilioSessionActionConfig,
    TwilioSessionActionExecutor,
)

_half_second_delay = pytest.mark.parametrize(
    "delay_ms",
    [
        pytest.param(
            delay_ms,
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason=(
                    "_apply_inter_digit_delay rounds to whole seconds and never "
                    "emits the 0.5 s 'w' marker"
                ),
            ),
        )
        for delay_ms in (500, 1500, 2500, 4500)
    ],
)
_whole_second_delay = pytest.mark.parametrize("delay_ms", [0, 1000, 2000, 10_000])


def _gaps_ms(sent: str) -> list[int]:
    """Return the pause in ms between each pair of consecutive digits in *sent*."""
    keys = list(re.finditer(r"[^wW]", sent))
    assert [key.group() for key in keys] == ["1", "2", "3"]
    return [
        sum(DTMF_PAUSES_MS[marker] for marker in sent[left.end() : right.start()])
        for left, right in pairwise(keys)
    ]


async def _twilio_rest_digits(delay_ms: int) -> str:
    """Return the ``<Play digits>`` value the Twilio REST path sends."""
    updates: list[dict[str, Any]] = []
    call = SimpleNamespace(update=lambda **kwargs: updates.append(kwargs))
    executor = TwilioSessionActionExecutor(
        TwilioSessionActionConfig(client=SimpleNamespace(calls=lambda _sid: call))
    )
    session = SimpleNamespace(transport=SimpleNamespace(call_sid="CA123"))

    await executor.execute(session, SendDTMFAction(digits="123", inter_digit_delay_ms=delay_ms))

    (update,) = updates
    play = ET.fromstring(update["twiml"].encode()).find("Play")
    assert play is not None
    return play.attrib["digits"]


async def _telnyx_digits(delay_ms: int) -> str:
    """Return the digits the Telnyx path passes to its ``send_dtmf`` command."""
    sent: list[str] = []

    async def send_dtmf(_call_control_id: str, digits: str) -> None:
        sent.append(digits)

    executor = TelnyxSessionActionExecutor(
        TelnyxSessionActionConfig(client=SimpleNamespace(send_dtmf=send_dtmf))
    )
    session = SimpleNamespace(transport=SimpleNamespace(call_control_id="CC123"))

    await executor.execute(session, SendDTMFAction(digits="123", inter_digit_delay_ms=delay_ms))

    (digits,) = sent
    return digits


@_half_second_delay
async def test_twilio_rest_honours_half_second_delay(delay_ms: int) -> None:
    assert _gaps_ms(await _twilio_rest_digits(delay_ms)) == [delay_ms, delay_ms]


@_half_second_delay
async def test_telnyx_honours_half_second_delay(delay_ms: int) -> None:
    assert _gaps_ms(await _telnyx_digits(delay_ms)) == [delay_ms, delay_ms]


@_whole_second_delay
async def test_twilio_rest_honours_whole_second_delay(delay_ms: int) -> None:
    assert _gaps_ms(await _twilio_rest_digits(delay_ms)) == [delay_ms, delay_ms]


@_whole_second_delay
async def test_telnyx_honours_whole_second_delay(delay_ms: int) -> None:
    assert _gaps_ms(await _telnyx_digits(delay_ms)) == [delay_ms, delay_ms]
