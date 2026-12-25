"""Session.play_dtmf_tones: DTMF tones in the audio."""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import pytest

from easycat.audio.convert import resample
from easycat.audio.dtmf_tones import DTMFToneConfig, dtmf_sequence_duration_ms, render_dtmf_pcm16
from easycat.audio.format import PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.events import AudioOut, Error, PlaybackMarkAck
from easycat.providers import protected_playback
from easycat.session._session import Session
from easycat.session._types import SessionParts
from easycat.session.media_output import SessionMediaOutput
from tests.session._session_core_helpers import _make_chunk
from tests.session._tones import (
    WAIT_S,
    GuardTransport,
    MarkOnlyTransport,
    RecordingTransport,
    tone_session,
)
from tests.telephony._dtmf_decoder import decode_dtmf


def _contiguous(kinds: list[str], kind: str) -> bool:
    positions = [index for index, value in enumerate(kinds) if value == kind]
    return bool(positions) and positions == list(range(positions[0], positions[-1] + 1))


async def test_queued_tts_goes_out_before_fence_and_tones() -> None:
    transport = GuardTransport(tts_send_delay_s=0.005)
    async with tone_session(transport) as session:
        for _ in range(5):
            await session._audio_output._outbound_queue.put(_make_chunk())
        playback = await session.play_dtmf_tones("12#")
        transport.ack()
        assert await playback.wait(WAIT_S) == "played"

    kinds = transport.kinds()
    fence = kinds.index("fence")
    assert kinds[:fence] == ["audio"] * 5
    assert kinds[fence + 1] == "begin"
    assert kinds[fence + 2] == "tone"
    assert kinds.index("end") == len(kinds) - 1 - kinds[::-1].index("tone") + 1
    assert transport.untagged_tones == 0
    assert decode_dtmf(transport.tone_pcm()) == "12#"
    assert transport.tone_pcm() == render_dtmf_pcm16("12#")
    assert playback.key_count == 3
    assert playback.duration_ms == dtmf_sequence_duration_ms("12#")
    assert playback.mark_name == "easycat_dtmf_1"
    assert playback.delivery == "in_band"
    assert transport.max_durations == [pytest.approx(playback.duration_ms / 1000 + 5.0)]


async def test_concurrent_tts_never_interleaves_with_tone_frames() -> None:
    transport = GuardTransport(pause_after_tone_frames=4)
    transport.audio_target = 10
    async with tone_session(transport) as session:
        play = asyncio.create_task(session.play_dtmf_tones("1234"))
        await asyncio.wait_for(transport.paused.wait(), WAIT_S)
        for _ in range(10):
            await session._audio_output._outbound_queue.put(_make_chunk())
        await asyncio.sleep(0.02)
        transport.resume.set()
        playback = await asyncio.wait_for(play, WAIT_S)
        transport.ack()
        await asyncio.wait_for(transport.audio_target_reached.wait(), WAIT_S)
        assert await playback.wait(WAIT_S) == "played"

    kinds = transport.kinds()
    assert _contiguous(kinds, "tone")
    assert kinds.index("end") > max(i for i, k in enumerate(kinds) if k == "tone")
    assert min(i for i, k in enumerate(kinds) if k == "audio") > kinds.index("end")
    assert decode_dtmf(transport.tone_pcm()) == "1234"


async def test_unconfirmed_fence_still_sends_tones() -> None:
    transport = GuardTransport()
    transport.fence_result = False
    async with tone_session(transport) as session:
        playback = await session.play_dtmf_tones("5")
        transport.ack()
        assert await playback.wait(WAIT_S) == "played"
    assert decode_dtmf(transport.tone_pcm()) == "5"


async def test_barge_in_and_caller_cancellation_do_not_split_the_sequence() -> None:
    transport = GuardTransport(pause_after_tone_frames=3)
    async with tone_session(transport) as session:
        play = asyncio.create_task(session.play_dtmf_tones("123"))
        await asyncio.wait_for(transport.paused.wait(), WAIT_S)
        play.cancel()
        await session.cancel_tts_playback()
        transport.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await play
        await asyncio.wait_for(transport.ended.wait(), WAIT_S)
        # The clear was deferred by the guard, never written mid-sequence.
        assert "clear" not in transport.kinds()
        transport.ack()

    kinds = transport.kinds()
    assert "clear_deferred" in kinds
    assert kinds.index("clear") > kinds.index("end")
    assert _contiguous([k for k in kinds if k != "clear_deferred"], "tone")
    assert decode_dtmf(transport.tone_pcm()) == "123"
    # Only the context-manager force stop aborted (all guards); never the burst.
    assert transport.aborts in ([], [None])


async def test_cancel_tts_playback_on_plain_transport_still_submits_every_tone() -> None:
    """The session keeps submitting the burst after a mid-sequence barge-in.

    This covers submission only: a plain transport has no ``ProtectedPlayback``
    guard, so its ``clear`` (recorded mid-sequence here) may still discard
    tone frames it had buffered. A protected-playback transport (see
    ``test_barge_in_and_caller_cancellation_do_not_split_the_sequence``)
    instead defers the ``clear`` until the tones are acknowledged or the
    guard expires; neither test proves what the far end actually heard.
    """
    transport = RecordingTransport(pause_after_tone_frames=2)
    async with tone_session(transport) as session:
        play = asyncio.create_task(session.play_dtmf_tones("98"))
        await asyncio.wait_for(transport.paused.wait(), WAIT_S)
        await session.cancel_tts_playback()
        transport.resume.set()
        playback = await asyncio.wait_for(play, WAIT_S)
        assert playback.mark_name is None
    kinds = transport.kinds()
    first_tone = kinds.index("tone")
    last_tone = len(kinds) - 1 - kinds[::-1].index("tone")
    assert first_tone < kinds.index("clear") < last_tone
    assert decode_dtmf(transport.tone_pcm()) == "98"


async def test_bursts_are_serialized() -> None:
    transport = GuardTransport()
    async with tone_session(transport) as session:
        first, second = await asyncio.gather(
            session.play_dtmf_tones("1"), session.play_dtmf_tones("2")
        )
        transport.ack()
    kinds = transport.kinds()
    assert kinds.count("fence") == 2
    # Each burst is fence, begin, tones, end with nothing in between.
    first_end = kinds.index("end")
    assert kinds[first_end + 1] == "fence"
    assert decode_dtmf(transport.tone_pcm()) == "12"
    assert first.key_count == second.key_count == 1


async def test_force_stop_releases_held_send_promptly() -> None:
    transport = GuardTransport()
    session = tone_session(transport)
    await session.start()
    playback = await session.play_dtmf_tones("7")
    # Guard still armed (no ack): a barge-in clear is deferred and later TTS
    # is held behind it, pinning the send lock inside the drain task.
    await session.cancel_tts_playback()
    await session._audio_output._outbound_queue.put(_make_chunk())
    await asyncio.sleep(0.02)
    assert not transport.hold.is_set()

    await asyncio.wait_for(session.stop(force=True), 2.0)

    assert None in transport.aborts
    assert await playback.wait(0) == "disconnected"


async def test_graceful_stop_settles_unacknowledged_playback() -> None:
    transport = GuardTransport()
    session = tone_session(transport)
    await session.start()
    playback = await session.play_dtmf_tones("8")
    await asyncio.wait_for(session.stop(), WAIT_S)
    assert await playback.wait(0) == "disconnected"


class _Fixed16kTransport(RecordingTransport):
    """Plays every frame at its own 16 kHz rate, ignoring ``chunk.format``."""

    audio_format = PCM16_MONO_16K


class _PreferredStereoTransport(RecordingTransport):
    preferred_tts_output_format = AudioFormat(sample_rate=16000, channels=2, sample_width=2)


async def test_tones_are_rendered_in_the_transport_output_format() -> None:
    transport = _Fixed16kTransport()
    async with tone_session(transport) as session:
        playback = await session.play_dtmf_tones("159#")

    frames = [chunk for kind, chunk in transport.wire if kind == "tone"]
    assert {frame.format for frame in frames} == {PCM16_MONO_16K}
    # 20 ms frames at the transport rate (the last one may be shorter).
    assert {len(frame.data) for frame in frames[:-1]} == {640}
    pcm = transport.tone_pcm()
    assert len(pcm) == playback.duration_ms * 32
    assert decode_dtmf(resample(pcm, 16000, 8000)) == "159#"


async def test_tones_follow_a_multichannel_preferred_format() -> None:
    transport = _PreferredStereoTransport()
    async with tone_session(transport) as session:
        await session.play_dtmf_tones("7")

    frames = [chunk for kind, chunk in transport.wire if kind == "tone"]
    assert {frame.format.channels for frame in frames} == {2}
    stereo = transport.tone_pcm()
    left = b"".join(stereo[i : i + 2] for i in range(0, len(stereo), 4))
    right = b"".join(stereo[i + 2 : i + 4] for i in range(0, len(stereo), 4))
    assert left == right
    assert decode_dtmf(resample(left, 16000, 8000)) == "7"


@pytest.mark.parametrize("handler_kind", ["audio_out", "error"])
async def test_stop_from_an_outbound_handler_does_not_wait_on_a_pending_burst(
    handler_kind: str,
) -> None:
    """A stop() run on the drain task must not join a burst that needs its lock."""
    transport = RecordingTransport(tts_send_delay_s=0.01)
    if handler_kind == "error":

        async def failing_send(chunk: AudioChunk) -> bool:
            if not getattr(chunk, "_easycat_dtmf_tone", False):
                await asyncio.sleep(0.01)
                raise RuntimeError("send failed")
            return True

        transport.send_audio = failing_send  # type: ignore[method-assign]
    session = tone_session(transport)
    state: dict[str, bool] = {}
    stopped = asyncio.Event()

    async def stop_once(event: Any) -> None:
        if state.get("called") or getattr(getattr(event, "chunk", None), "_easycat_dtmf_tone", 0):
            return
        state["called"] = True
        await session.stop()
        state["done"] = True
        stopped.set()

    session.on(AudioOut if handler_kind == "audio_out" else Error, stop_once)
    await session.start()
    await session._audio_output._outbound_queue.put(_make_chunk())
    play = asyncio.create_task(session.play_dtmf_tones("1"))

    await asyncio.wait_for(stopped.wait(), WAIT_S)
    assert state == {"called": True, "done": True}
    results = await asyncio.gather(play, return_exceptions=True)
    assert isinstance(results[0], (asyncio.CancelledError, RuntimeError))


async def test_stop_from_a_tone_handler_does_not_wait_on_a_queued_burst() -> None:
    """A tone's AudioOut handler runs on the burst that holds the DTMF lock."""
    transport = RecordingTransport()
    session = tone_session(transport)
    state: dict[str, bool] = {}
    stopped = asyncio.Event()

    async def stop_on_first_tone(event: AudioOut) -> None:
        if state.get("called") or not getattr(event.chunk, "_easycat_dtmf_tone", False):
            return
        state["called"] = True
        # Let the second burst queue up behind the lock this task holds.
        for _ in range(200):
            if len(session._runtime_scope.tasks("dtmf_tone_playback")) >= 2:
                break
            await asyncio.sleep(0)
        assert len(session._runtime_scope.tasks("dtmf_tone_playback")) == 2
        await session.stop()
        stopped.set()

    session.on(AudioOut, stop_on_first_tone)
    await session.start()
    first = asyncio.create_task(session.play_dtmf_tones("1"))
    second = asyncio.create_task(session.play_dtmf_tones("2"))

    # A burst may take about 20 s. That is what stop() would wait if it joined it.
    await asyncio.wait_for(stopped.wait(), 2.0)
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[1], (asyncio.CancelledError, RuntimeError))
    assert "2" not in decode_dtmf(transport.tone_pcm())


@pytest.mark.parametrize("handler_on", ["tts_frame", "tone_frame"])
async def test_play_dtmf_tones_from_an_outbound_handler_is_rejected(handler_on: str) -> None:
    """A burst awaited on the send-lock holder would deadlock; it raises instead."""
    transport = RecordingTransport()
    session = tone_session(transport)
    errors: list[BaseException] = []
    handled = asyncio.Event()

    async def nested_burst(event: AudioOut) -> None:
        is_tone = bool(getattr(event.chunk, "_easycat_dtmf_tone", False))
        if handled.is_set() or is_tone != (handler_on == "tone_frame"):
            return
        try:
            await session.play_dtmf_tones("2")
        except RuntimeError as exc:
            errors.append(exc)
        handled.set()

    session.on(AudioOut, nested_burst)
    async with session:
        if handler_on == "tts_frame":
            await session._audio_output._outbound_queue.put(_make_chunk())
        else:
            await session.play_dtmf_tones("1")
        await asyncio.wait_for(handled.wait(), 2.0)

    assert len(errors) == 1
    message = str(errors[0])
    assert "asyncio.create_task" in message
    assert "2" not in message
    assert "2" not in decode_dtmf(transport.tone_pcm())


async def test_mark_acknowledged_before_send_returns_leaves_no_pending_entry() -> None:
    transport = MarkOnlyTransport()
    async with tone_session(transport) as session:
        output = session._audio_output
        send_mark = transport.send_playback_mark

        async def ack_inline(name: str | None = None) -> str:
            mark = await send_mark(name)
            output.on_playback_ack(PlaybackMarkAck(mark_name=mark, session_id=session.session_id))
            return mark

        transport.send_playback_mark = ack_inline  # type: ignore[method-assign]
        playback = await session.play_dtmf_tones("3")
        assert await playback.wait(0) == "played"
        assert output.tones._pending == {}
        assert output.tones._mark_waiters == {}


async def test_mark_only_transport_resolves_through_router_waiter() -> None:
    transport = MarkOnlyTransport()
    async with tone_session(transport) as session:
        playback = await session.play_dtmf_tones("3")
        assert playback.mark_name == "easycat_dtmf_1"
        assert transport.kinds()[-1] == "mark"
        assert not playback.done()
        await session.event_bus.emit(
            PlaybackMarkAck(mark_name="easycat_dtmf_1", session_id=session.session_id)
        )
        assert await playback.wait(WAIT_S) == "played"


async def test_mark_only_transport_locally_retired_mark_is_not_played() -> None:
    """A mark the transport expired itself (clear/stop/close) confirms nothing."""
    transport = MarkOnlyTransport()
    async with tone_session(transport) as session:
        playback = await session.play_dtmf_tones("3")
        assert playback.mark_name is not None
        await session.event_bus.emit(
            PlaybackMarkAck(
                mark_name=playback.mark_name,
                session_id=session.session_id,
                retired=True,
            )
        )
        assert await playback.wait(WAIT_S) == "disconnected"
        assert session._audio_output.tones._mark_waiters == {}


async def test_mark_only_transport_times_out_without_ack(monkeypatch) -> None:
    monkeypatch.setattr("easycat.session._dtmf_burst._COMPLETION_MARGIN_S", 0.0)
    config = DTMFToneConfig(tone_ms=40, gap_ms=40, lead_in_ms=0, tail_ms=0)
    async with tone_session(MarkOnlyTransport()) as session:
        playback = await session.play_dtmf_tones("3", tone_config=config)
        assert await playback.wait(WAIT_S) == "timeout"
        assert playback.done()


async def test_bare_transport_reports_estimated_completion() -> None:
    transport = RecordingTransport()
    config = DTMFToneConfig(tone_ms=40, gap_ms=40, lead_in_ms=0, tail_ms=0)
    async with tone_session(transport) as session:
        playback = await session.play_dtmf_tones("*", tone_config=config)
        assert playback.mark_name is None
        assert protected_playback(transport) is None
        assert await playback.wait(WAIT_S) == "estimated"


async def test_raises_when_not_running() -> None:
    session = tone_session(RecordingTransport())
    with pytest.raises(RuntimeError, match="not running"):
        await session.play_dtmf_tones("1")


async def test_raises_after_stop() -> None:
    transport = RecordingTransport()
    session = tone_session(transport)
    await session.start()
    await session.stop()
    with pytest.raises(RuntimeError, match="Session has been stopped"):
        await session.play_dtmf_tones("1")


async def test_raises_in_text_session_mode() -> None:
    session = Session(SessionParts(runtime_mode="text_session"))
    with pytest.raises(RuntimeError, match="text only"):
        await session.play_dtmf_tones("1")


@pytest.mark.parametrize("digits", ['1"/><Say>', "١٢", "", "a"])
async def test_invalid_digits_are_rejected_without_echo(digits: str) -> None:
    transport = RecordingTransport()
    async with tone_session(transport) as session:
        with pytest.raises(ValueError) as excinfo:
            await session.play_dtmf_tones(digits)
    if len(digits) > 1:
        assert digits not in str(excinfo.value)
    assert transport.wire == []


@pytest.mark.parametrize("fence_timeout_s", [0, -1.0, float("inf"), float("nan"), True])
async def test_invalid_fence_timeout_is_rejected(fence_timeout_s: Any) -> None:
    async with tone_session(RecordingTransport()) as session:
        with pytest.raises(ValueError, match="fence_timeout_s"):
            await session.play_dtmf_tones("1", fence_timeout_s=fence_timeout_s)


@pytest.mark.parametrize("fence_timeout_s", [10**400, -(10**400)], ids=["huge", "huge_negative"])
async def test_huge_integer_fence_timeout_is_rejected_with_value_error(
    fence_timeout_s: int,
) -> None:
    transport = RecordingTransport()
    async with tone_session(transport) as session:
        with pytest.raises(ValueError, match="fence_timeout_s"):
            await session.play_dtmf_tones("1", fence_timeout_s=fence_timeout_s)
    assert transport.wire == []


async def test_rejected_frame_aborts_guard_and_raises() -> None:
    transport = GuardTransport(accepted=False)
    async with tone_session(transport) as session:
        with pytest.raises(RuntimeError, match="transport rejected DTMF audio"):
            await session.play_dtmf_tones("12")
        assert len(transport.aborts) == 1
        assert transport.aborts[0] is not None
        assert "end" not in transport.kinds()
        assert transport.kinds().count("tone") == 1


async def test_media_output_delegates_to_the_session() -> None:
    transport = RecordingTransport()
    async with tone_session(transport) as session:
        output = SessionMediaOutput(session)
        assert output.session is session
        playback = await output.play_dtmf_tones("6", inter_digit_delay_ms=0)
        assert playback.key_count == 1
    assert decode_dtmf(transport.tone_pcm()) == "6"


async def test_media_output_does_not_keep_the_session_alive() -> None:
    session = tone_session(RecordingTransport())
    output = SessionMediaOutput(session)
    del session
    gc.collect()
    assert output.session is None
    with pytest.raises(RuntimeError, match="gone"):
        await output.play_dtmf_tones("1")
    with pytest.raises(RuntimeError, match="gone"):
        await output.synthesize_bypass("hello")
