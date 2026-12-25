"""A burst can be called off until its first frame goes out."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from easycat.audio.dtmf_tones import DTMFPlaybackCancelled
from easycat.session.media_output import SessionMediaOutput
from tests.session._session_core_helpers import _make_chunk
from tests.session._tones import WAIT_S, GuardTransport, tone_session
from tests.telephony._dtmf_decoder import decode_dtmf


class _BlockingFenceTransport(GuardTransport):
    """Guard transport whose playout fence waits until the test releases it."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.fence_started = asyncio.Event()
        self.fence_release = asyncio.Event()

    async def wait_playout_fence(self, *, timeout_s: float) -> bool:
        self.wire.append(("fence", timeout_s))
        self.fence_started.set()
        await self.fence_release.wait()
        return self.fence_result


async def test_in_band_ivr_sender_called_off_during_fence_sends_no_tone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A HUMAN transition while the fence is pending never presses the key."""
    from easycat.telephony.ivr import InBandDTMFDelivery

    transport = _BlockingFenceTransport(tts_send_delay_s=0.005)
    active = True
    async with tone_session(transport) as session:
        delivery = InBandDTMFDelivery()
        delivery.bind_output(SessionMediaOutput(session))
        for _ in range(3):
            await session._audio_output._outbound_queue.put(_make_chunk())
        with caplog.at_level("DEBUG"):
            sending = asyncio.create_task(
                delivery.send_dtmf_with_retry("4321", should_continue=lambda: active)
            )
            await asyncio.wait_for(transport.fence_started.wait(), WAIT_S)
            active = False
            transport.fence_release.set()
            assert await asyncio.wait_for(sending, WAIT_S) is False

    kinds = transport.kinds()
    assert kinds[:3] == ["audio"] * 3
    assert "tone" not in kinds
    assert "begin" not in kinds
    assert transport.tone_frames == 0
    assert not any("4321" in message for message in caplog.messages)


def _gate_drain(output: Any) -> tuple[asyncio.Event, asyncio.Event]:
    """Make the drain wait signal entry and block until released."""
    entered = asyncio.Event()
    release = asyncio.Event()
    original = output.await_drain

    async def gated_drain(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    output.await_drain = gated_drain
    return entered, release


async def test_called_off_during_drain_skips_the_fence() -> None:
    transport = GuardTransport()
    active = True
    async with tone_session(transport) as session:
        entered, release = _gate_drain(session._audio_output)
        playing = asyncio.create_task(session.play_dtmf_tones("9", should_continue=lambda: active))
        # The session-level check has passed once the burst waits on the drain.
        await asyncio.wait_for(entered.wait(), WAIT_S)
        active = False
        release.set()
        with pytest.raises(DTMFPlaybackCancelled) as excinfo:
            await asyncio.wait_for(playing, WAIT_S)
    assert "9" not in str(excinfo.value)
    kinds = transport.kinds()
    assert "fence" not in kinds
    assert "begin" not in kinds
    assert "tone" not in kinds


class _StreamGuardTransport(_BlockingFenceTransport):
    """Guard transport that names its active stream, like Twilio's streamSid."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stream_id: str | None = "MZ-first"

    def protected_playback_stream_id(self) -> str | None:
        return self.stream_id


async def test_burst_queued_across_a_stream_replacement_is_called_off() -> None:
    transport = _StreamGuardTransport()
    transport.fence_release.set()
    async with tone_session(transport) as session:
        entered, release = _gate_drain(session._audio_output)
        playing = asyncio.create_task(session.play_dtmf_tones("7"))
        await asyncio.wait_for(entered.wait(), WAIT_S)
        transport.stream_id = "MZ-replacement"
        release.set()
        with pytest.raises(DTMFPlaybackCancelled) as excinfo:
            await asyncio.wait_for(playing, WAIT_S)
    assert "7" not in str(excinfo.value)
    kinds = transport.kinds()
    assert "fence" not in kinds
    assert "begin" not in kinds
    assert "tone" not in kinds


@pytest.mark.parametrize("replaced", [True, False], ids=["replaced", "same-stream"])
async def test_stream_replacement_during_the_fence_sends_no_tone(replaced: bool) -> None:
    transport = _StreamGuardTransport()
    async with tone_session(transport) as session:
        playing = asyncio.create_task(session.play_dtmf_tones("7"))
        await asyncio.wait_for(transport.fence_started.wait(), WAIT_S)
        if replaced:
            transport.stream_id = "MZ-replacement"
        transport.fence_release.set()
        if replaced:
            with pytest.raises(DTMFPlaybackCancelled):
                await asyncio.wait_for(playing, WAIT_S)
        else:
            await asyncio.wait_for(playing, WAIT_S)
    kinds = transport.kinds()
    if replaced:
        assert "begin" not in kinds
        assert "tone" not in kinds
    else:
        assert decode_dtmf(transport.tone_pcm()) == "7"


async def test_stream_replaced_while_rendering_calls_the_burst_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The burst binds to the stream active at the call, not after rendering."""
    from easycat.session import _dtmf_output

    transport = _StreamGuardTransport()
    transport.fence_release.set()
    original_render = _dtmf_output.render_dtmf_pcm16_async

    async def render_across_a_replacement(*args: Any, **kwargs: Any) -> bytes:
        pcm = await original_render(*args, **kwargs)
        transport.stream_id = "MZ-replacement"
        return pcm

    monkeypatch.setattr(_dtmf_output, "render_dtmf_pcm16_async", render_across_a_replacement)
    async with tone_session(transport) as session:
        with pytest.raises(DTMFPlaybackCancelled) as excinfo:
            await asyncio.wait_for(session.play_dtmf_tones("7"), WAIT_S)
    assert "7" not in str(excinfo.value)
    kinds = transport.kinds()
    assert "fence" not in kinds
    assert "begin" not in kinds
    assert "tone" not in kinds


class _FlakyStreamIdTransport(_StreamGuardTransport):
    """Stream-identity hook that raises on its first read only."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.stream_reads = 0

    def protected_playback_stream_id(self) -> str | None:
        self.stream_reads += 1
        if self.stream_reads == 1:
            raise RuntimeError("stream identity unavailable")
        return super().protected_playback_stream_id()


async def test_raising_stream_id_hook_calls_the_burst_off() -> None:
    """A present hook that raises leaves the stream unknown, so nothing is sent."""
    transport = _FlakyStreamIdTransport()
    transport.fence_release.set()
    async with tone_session(transport) as session:
        with pytest.raises(DTMFPlaybackCancelled) as excinfo:
            await asyncio.wait_for(session.play_dtmf_tones("7"), WAIT_S)
        assert transport.stream_reads >= 2
        # The next burst binds afresh and plays.
        playback = await asyncio.wait_for(session.play_dtmf_tones("8"), WAIT_S)
        transport.ack()
        assert await playback.wait(WAIT_S) == "played"
    assert "7" not in str(excinfo.value)
    assert transport.kinds().count("fence") == 1
    assert decode_dtmf(transport.tone_pcm()) == "8"


class _ContentionSignallingLock(asyncio.Lock):
    """Lock that signals when an acquirer has to wait for it."""

    def __init__(self) -> None:
        super().__init__()
        self.contended = asyncio.Event()

    async def acquire(self) -> bool:
        if self.locked():
            self.contended.set()
        return await super().acquire()


async def test_stream_replaced_while_waiting_for_the_send_lock_sends_no_fence() -> None:
    transport = _StreamGuardTransport()
    transport.fence_release.set()
    async with tone_session(transport) as session:
        output = session._audio_output
        lock = _ContentionSignallingLock()
        output.send_lock = lock
        await lock.acquire()  # speech still sending after a timed-out drain
        playing = asyncio.create_task(session.play_dtmf_tones("7"))
        await asyncio.wait_for(lock.contended.wait(), WAIT_S)
        transport.stream_id = "MZ-replacement"
        lock.release()
        with pytest.raises(DTMFPlaybackCancelled):
            await asyncio.wait_for(playing, WAIT_S)
    kinds = transport.kinds()
    assert "fence" not in kinds
    assert "begin" not in kinds
    assert "tone" not in kinds


async def test_predicate_is_ignored_once_the_first_frame_is_sent() -> None:
    transport = GuardTransport(pause_after_tone_frames=2)
    active = True
    async with tone_session(transport) as session:
        play = asyncio.create_task(session.play_dtmf_tones("12", should_continue=lambda: active))
        await asyncio.wait_for(transport.paused.wait(), WAIT_S)
        active = False
        transport.resume.set()
        playback = await asyncio.wait_for(play, WAIT_S)
        transport.ack()
        assert await playback.wait(WAIT_S) == "played"
    assert decode_dtmf(transport.tone_pcm()) == "12"
    # Only the session stop's release-all abort; the burst's own guard was not aborted.
    assert all(token is None for token in transport.aborts)
    assert "end" in transport.kinds()
