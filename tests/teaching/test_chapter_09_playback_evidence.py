"""Keep Chapter 9's account of how EasyCat knows what has been played accurate."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from easycat.runtime.capabilities import (
    pending_playout_ms,
    playback_acknowledgements,
    transport_reports_audio_delivery,
)
from easycat.session._audio_router import _PlayoutClock
from easycat.transports.local import LocalTransport
from easycat.transports.telnyx_media import TelnyxTransport
from easycat.transports.twilio_media import TwilioTransport
from easycat.transports.webrtc import WebRTCTransport
from easycat.transports.websocket import WebSocketTransport
from easycat.transports.webtransport import WebTransportTransport

README = Path(__file__).resolve().parents[2] / "docs/teaching/09-interruption/README.md"


def evidence(transport: object) -> tuple[bool, bool]:
    """(says how much is left to play, returns marks from the far end)"""
    return (
        pending_playout_ms(transport) is not None,
        playback_acknowledgements(transport) is not None,
    )


ON_THIS_SIDE = "| on this side, in `LocalTransport` or WebRTC | it asks"
IN_A_BROWSER = "| in a browser behind a WebSocket or WebTransport | it calculates |"
ON_THE_PHONE = "| at Twilio or Telnyx | it calculates, and the phone company confirms |"


@pytest.mark.parametrize(
    ("transport_class", "row"),
    [
        (LocalTransport, ON_THIS_SIDE),
        (WebRTCTransport, ON_THIS_SIDE),
        (WebSocketTransport, IN_A_BROWSER),
        (WebTransportTransport, IN_A_BROWSER),
        (TwilioTransport, ON_THE_PHONE),
        (TelnyxTransport, ON_THE_PHONE),
    ],
)
def test_transports_report_playback_the_way_the_chapter_says(transport_class, row) -> None:
    asks, confirms = evidence(transport_class())
    assert asks == ("it asks" in row)
    assert confirms == ("confirms" in row)
    assert row in README.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("transport_class", "reports"),
    [(LocalTransport, True), (TwilioTransport, False), (WebSocketTransport, False)],
)
def test_only_a_queue_on_this_side_reports_each_piece_as_it_is_played(
    transport_class, reports
) -> None:
    assert transport_reports_audio_delivery(transport_class()) is reports


def test_the_playout_clock_waits_for_the_length_of_the_sound(monkeypatch) -> None:
    """The chapter's example: ten seconds of audio, all of it sent within two."""
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    clock = _PlayoutClock()
    for _ in range(10):
        clock.add(1.0)
        now += 0.2

    assert clock.remaining_s() == pytest.approx(8.0)

    # A queue that has run dry starts again from now, not from the past.
    now += 60
    assert clock.remaining_s() == 0
    clock.add(1.0)
    assert clock.remaining_s() == pytest.approx(1.0)
