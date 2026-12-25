"""A long burst waits for the playout, because a full queue drops frames."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from easycat.audio.format import AudioChunk
from easycat.events import TransportAudioDelivered
from tests.session._tones import WAIT_S, RecordingTransport, ReportingTransport, tone_session
from tests.telephony._dtmf_decoder import decode_dtmf


class _BoundedPlayoutTransport(RecordingTransport):
    """Reporting transport with a bounded playout queue, like WebRTC's.

    ``send_audio`` rejects a frame when the queue is full; a playout task
    drains one frame per tick and reports it delivered.
    """

    reports_audio_delivery = True

    def __init__(self, *, capacity: int, tick_s: float = 0.001, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.bus: Any = None
        self.capacity = capacity
        self.tick_s = tick_s
        self.queue: asyncio.Queue[AudioChunk] = asyncio.Queue()
        self.rejected = 0
        self.max_depth = 0
        self._playout: asyncio.Task[None] | None = None

    async def send_audio(self, chunk: AudioChunk) -> bool:
        if self.queue.qsize() >= self.capacity:
            self.rejected += 1
            return False
        accepted = await super().send_audio(chunk)
        self.queue.put_nowait(chunk)
        self.max_depth = max(self.max_depth, self.queue.qsize())
        if self._playout is None:
            self._playout = asyncio.create_task(self._play())
        return accepted

    async def _play(self) -> None:
        while True:
            chunk = await self.queue.get()
            await asyncio.sleep(self.tick_s)
            await self.bus.emit(
                TransportAudioDelivered(
                    chunk=AudioChunk(
                        data=chunk.data,
                        format=chunk.format,
                        _easycat_dtmf_tone=getattr(chunk, "_easycat_dtmf_tone", False) is True,
                    ),
                    session_id=getattr(chunk, "_easycat_session_id", None),
                )
            )

    async def disconnect(self) -> None:
        if self._playout is not None:
            self._playout.cancel()
        await super().disconnect()


async def test_long_burst_is_paced_to_a_bounded_playout_queue() -> None:
    # 11 keys is about 2.3 s of 20 ms frames: more than a 30-frame queue holds.
    transport = _BoundedPlayoutTransport(capacity=30)
    session = tone_session(transport)
    transport.bus = session.event_bus
    async with session:
        playback = await session.play_dtmf_tones("12345678901")
        assert await playback.wait(timeout=WAIT_S) == "estimated"

    assert transport.rejected == 0
    assert transport.max_depth <= 30
    assert decode_dtmf(transport.tone_pcm()) == "12345678901"


class _ManualPlayoutTransport(RecordingTransport):
    """Reporting transport with a bounded queue that plays only when told to.

    No pending-playout hook (like WebRTC), so a burst does not wait for an
    earlier burst's frames to play before it starts.
    """

    reports_audio_delivery = True

    def __init__(self, *, capacity: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.bus: Any = None
        self.capacity = capacity
        self.queue: list[AudioChunk] = []
        self.rejected = 0
        self.max_depth = 0

    async def send_audio(self, chunk: AudioChunk) -> bool:
        if len(self.queue) >= self.capacity:
            self.rejected += 1
            return False
        accepted = await super().send_audio(chunk)
        self.queue.append(chunk)
        self.max_depth = max(self.max_depth, len(self.queue))
        return accepted

    async def play_one(self) -> None:
        if not self.queue:
            return
        chunk = self.queue.pop(0)
        await self.bus.emit(
            TransportAudioDelivered(
                chunk=AudioChunk(
                    data=chunk.data,
                    format=chunk.format,
                    _easycat_dtmf_tone=getattr(chunk, "_easycat_dtmf_tone", False) is True,
                ),
                session_id=getattr(chunk, "_easycat_session_id", None),
            )
        )

    async def clear_audio(self) -> None:
        self.queue.clear()
        await super().clear_audio()


def _play_while_pacing_waits(output: Any, transport: _ManualPlayoutTransport) -> list[int]:
    """Play one queued frame whenever tone pacing waits for playout progress."""
    depths: list[int] = []
    original_wait = output.tones._progress.wait

    async def wait_with_playout() -> bool:
        depths.append(len(transport.queue))
        await transport.play_one()
        return await original_wait()

    output.tones._progress.wait = wait_with_playout
    return depths


async def test_back_to_back_bursts_stay_within_the_pacing_window() -> None:
    """A burst counts the earlier burst's unplayed frames instead of starting at zero."""
    # One key is 13 frames (260 ms); three back-to-back bursts would hold 39
    # frames while the 500 ms window allows 25.
    transport = _ManualPlayoutTransport(capacity=30)
    session = tone_session(transport)
    transport.bus = session.event_bus
    async with session:
        output = session._audio_output
        waits = _play_while_pacing_waits(output, transport)
        for key in "123":
            await asyncio.wait_for(session.play_dtmf_tones(key), WAIT_S)
        assert waits
        assert output.tones._ms_in_flight == pytest.approx(20 * len(transport.queue))
    assert transport.rejected == 0
    assert transport.max_depth <= 25
    assert decode_dtmf(transport.tone_pcm()) == "123"


async def test_a_transport_clear_forgets_unplayed_tone_frames() -> None:
    """Cleared frames never report played, so a clear drops their pacing share."""
    transport = _ManualPlayoutTransport(capacity=60)
    session = tone_session(transport)
    transport.bus = session.event_bus
    async with session:
        output = session._audio_output
        waits = _play_while_pacing_waits(output, transport)
        await asyncio.wait_for(session.play_dtmf_tones("1"), WAIT_S)
        assert output.tones._ms_in_flight > 0
        await session.cancel_tts_playback()
        assert transport.queue == []
        assert output.tones._ms_in_flight == 0.0
        # The next burst gets the whole window again: 25 frames before a wait.
        await asyncio.wait_for(session.play_dtmf_tones("234"), WAIT_S)
        assert waits and waits[0] == 25


async def test_a_pacing_stall_stops_the_burst_and_keeps_the_bookings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stall does not prove queued frames were discarded: stop, never overrun."""
    monkeypatch.setattr("easycat.session._dtmf_burst._TONE_PACING_STALL_S", 0)
    transport = _ManualPlayoutTransport(capacity=30)  # stalled: never plays
    session = tone_session(transport)
    transport.bus = session.event_bus
    async with session:
        output = session._audio_output
        # Four keys are 43 frames; the 500 ms window fills at 25 queued frames.
        with pytest.raises(RuntimeError, match="playout stalled"):
            await asyncio.wait_for(session.play_dtmf_tones("1234"), WAIT_S)
        assert transport.rejected == 0
        assert len(transport.queue) == 25
        # The 25 queued frames stay booked until a clear actually drops them.
        assert output.tones._ms_in_flight >= 500
        await session.cancel_tts_playback()
        assert output.tones._ms_in_flight == 0


async def test_inline_delivery_report_does_not_inflate_tone_pacing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A frame reported delivered inside ``send_audio`` is not counted as queued."""
    # Keep a regression fast: a stall would otherwise wait 2 s per frame.
    monkeypatch.setattr("easycat.session._dtmf_burst._TONE_PACING_STALL_S", 0.01)
    transport = ReportingTransport()
    session = tone_session(transport)
    transport.bus = session.event_bus
    stalls = 0
    async with session:
        output = session._audio_output
        original_wait = output.tones._progress.wait

        async def counting_wait() -> bool:
            nonlocal stalls
            stalls += 1
            return await original_wait()

        output.tones._progress.wait = counting_wait  # type: ignore[method-assign]
        # Four keys at the default timing is well over the 500 ms pacing window.
        await session.play_dtmf_tones("1234")
        assert output.tones._ms_in_flight == 0.0
    assert stalls == 0
    assert decode_dtmf(transport.tone_pcm()) == "1234"
