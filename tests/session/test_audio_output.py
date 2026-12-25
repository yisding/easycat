"""The send loop: the queue, the first chunk of a reply, marks, waits and replay."""

from __future__ import annotations

import asyncio

import pytest

from easycat.audio.format import AudioChunk
from easycat.audio.queue import BoundedAudioQueue
from easycat.cancel import CancelToken
from easycat.events import (
    AudioOut,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Error,
    ErrorStage,
    PlaybackMarkAck,
    TransportAudioDelivered,
    TTSAudio,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._session import Session
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnManagerState
from tests.session._audio_helpers import (
    _AckTransport,
    _FakeTransport,
    _make_chunk,
    make_audio,
)
from tests.session._session_core_helpers import _full_config

_MODULE = "easycat.session._audio_output"


def test_inline_send_cohort_attaches_to_session_runtime_root() -> None:
    audio, state = make_audio()
    inline_scope = audio.output._inline_send_scope
    root = state["runtime_scope"]

    assert inline_scope.parent is root
    assert inline_scope.root is root
    assert inline_scope.owner_id == "session/audio-inline-send"
    assert inline_scope.survivor_registry is root.survivor_registry
    assert root.children() == (inline_scope,)


@pytest.mark.asyncio
async def test_outbound_drain_sends_queued_chunks_to_transport():
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport)
    state["running"] = False  # exit drain after queue empty

    await audio.output._outbound_queue.put(_make_chunk(byte_value=7))
    await audio.output._outbound_queue.put(_make_chunk(byte_value=8))

    await audio.output._drain_outbound_audio()

    assert len(transport.sent) == 2


@pytest.mark.asyncio
async def test_first_audio_sends_inline_only_when_outbound_path_is_idle():
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport)
    first = _make_chunk(byte_value=5)
    queued = _make_chunk(byte_value=6)

    # A live session without its outbound drain is not a valid direct-send
    # path (before Session.start or after outbound teardown).
    assert await audio.output.try_send_first_audio_inline(first) is False

    hold_active = asyncio.Event()
    active_task = asyncio.create_task(hold_active.wait())
    audio.output._outbound_task = active_task
    try:
        assert await audio.output.try_send_first_audio_inline(first) is True
        assert transport.sent == [first]

        await audio.output._outbound_queue.put(queued)
        assert await audio.output.try_send_first_audio_inline(_make_chunk(byte_value=7)) is False
        assert transport.sent == [first]
        assert state["queue"].qsize() == 1
    finally:
        active_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active_task
        audio.output._outbound_task = None


@pytest.mark.asyncio
async def test_nonblocking_transport_keeps_inline_send_in_caller_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ImmediateTransport(_FakeTransport):
        send_audio_is_nonblocking = True
        reports_audio_delivery = True

    transport = _ImmediateTransport()
    audio, state = make_audio(transport=transport)
    audio.output.start()

    def _unexpected_task(*args, **kwargs):
        _ = args, kwargs
        pytest.fail("nonblocking inline send should not create a child task")

    monkeypatch.setattr("easycat.session._audio_output.asyncio.create_task", _unexpected_task)

    assert await audio.output.try_send_first_audio_inline(_make_chunk()) is True
    assert len(transport.sent) == 1
    assert audio.output._outbound_in_flight == 0
    assert audio.output._outbound_idle.is_set()

    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_nonblocking_send_keeps_shield_when_delivery_handler_can_suspend() -> None:
    class _ImmediateTransport(_FakeTransport):
        send_audio_is_nonblocking = True

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    handler_finished = asyncio.Event()
    transport = _ImmediateTransport()
    audio, state = make_audio(transport=transport)

    async def _handle_audio_out(_event: AudioOut) -> None:
        handler_started.set()
        await release_handler.wait()
        handler_finished.set()

    state["bus"].subscribe(AudioOut, _handle_audio_out)
    audio.output.start()

    inline = asyncio.create_task(audio.output.try_send_first_audio_inline(_make_chunk()))
    await asyncio.wait_for(handler_started.wait(), timeout=1)
    inline.cancel()
    await asyncio.sleep(0)

    assert not inline.done()
    assert len(transport.sent) == 1
    assert audio.output._outbound_in_flight == 1

    release_handler.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(inline, timeout=1)

    assert handler_finished.is_set()
    assert audio.output._outbound_in_flight == 0

    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_inline_send_defers_caller_cancellation_until_transport_finishes():
    started = asyncio.Event()
    release = asyncio.Event()
    transport_cancelled = False

    class _SlowTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            nonlocal transport_cancelled
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                transport_cancelled = True
                raise
            self.sent.append(chunk)
            return True

    transport = _SlowTransport()
    audio, state = make_audio(transport=transport)
    audio.output.start()

    inline = asyncio.create_task(audio.output.try_send_first_audio_inline(_make_chunk()))
    await asyncio.wait_for(started.wait(), timeout=1)
    inline.cancel()
    await asyncio.sleep(0)

    assert not inline.done()
    assert not transport_cancelled
    assert audio.output._outbound_in_flight == 1

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(inline, timeout=1)

    assert not transport_cancelled
    assert len(transport.sent) == 1
    assert audio.output._outbound_in_flight == 0
    assert audio.output._outbound_idle.is_set()

    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_inline_send_keeps_stubborn_transport_owned_until_it_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    transport_cancelled = asyncio.Event()
    transport_disconnected = asyncio.Event()
    release = asyncio.Event()

    class _WedgedTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            _ = chunk
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                transport_cancelled.set()
                await release.wait()
            return True

        async def disconnect(self) -> None:
            transport_disconnected.set()

    monkeypatch.setattr(f"{_MODULE}.SESSION_INLINE_SEND_TIMEOUT_S", 0.02)
    monkeypatch.setattr(f"{_MODULE}.SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S", 0.02)
    audio, state = make_audio(transport=_WedgedTransport())
    audio.output.start()

    inline = asyncio.create_task(audio.output.try_send_first_audio_inline(_make_chunk()))
    await asyncio.wait_for(started.wait(), timeout=1)
    inline.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(inline, timeout=1)

    assert transport_cancelled.is_set()
    assert transport_disconnected.is_set()
    assert audio.output._outbound_in_flight == 1
    assert audio.output.send_lock.locked()
    assert not audio.output._outbound_idle.is_set()
    assert state["runtime_scope"].tasks("audio_inline_send")
    assert state["runtime_supervisor"].active_count == 1

    state["running"] = False
    stopping = asyncio.create_task(audio.output.stop())
    await asyncio.sleep(0)

    assert not stopping.done()

    release.set()
    await asyncio.wait_for(stopping, timeout=1)
    assert audio.output._outbound_in_flight == 0
    assert not audio.output.send_lock.locked()
    assert audio.output._outbound_idle.is_set()
    assert state["runtime_supervisor"].active_count == 0


@pytest.mark.asyncio
async def test_force_drain_parks_stubborn_inline_send_at_hard_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _CancellationResistantTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            _ = chunk
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
            return True

    monkeypatch.setattr(f"{_MODULE}.SESSION_INLINE_SEND_TIMEOUT_S", 0.01)
    monkeypatch.setattr(f"{_MODULE}.SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S", 0.01)
    audio, state = make_audio(transport=_CancellationResistantTransport())
    audio.output.start()
    inline = asyncio.create_task(audio.output.try_send_first_audio_inline(_make_chunk()))

    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        scope = state["runtime_scope"]
        signal = scope.signal_cohort("audio-inline-send", force=True)
        await asyncio.wait_for(scope.drain_cohort(signal), timeout=1)

        [owned_send] = scope.tasks("audio_inline_send")
        assert not owned_send.done()
        assert state["runtime_supervisor"].survivor_count == 1
        assert audio.output._outbound_in_flight == 1

        await asyncio.wait_for(audio.output.stop(force=True), timeout=0.1)
        assert not owned_send.done()
        assert state["runtime_supervisor"].survivor_count == 1

        inline.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(inline, timeout=1)

        release.set()
        await asyncio.wait_for(owned_send, timeout=1)
        await asyncio.sleep(0)

        assert scope.tasks("audio_inline_send") == ()
        assert state["runtime_supervisor"].survivor_count == 0
        assert audio.output._outbound_in_flight == 0
        assert audio.output._outbound_idle.is_set()
    finally:
        release.set()
        if not inline.done():
            inline.cancel()
        await asyncio.gather(inline, return_exceptions=True)
        state["running"] = False
        await audio.output.stop()


@pytest.mark.asyncio
async def test_inline_send_quota_rejection_releases_outbound_claim() -> None:
    audio, state = make_audio()
    audio.output.start()
    release = asyncio.Event()
    blocker = await audio.output._inline_send_scope.start_owned_task("blocker", release.wait)

    assert await audio.output.try_send_first_audio_inline(_make_chunk()) is False

    assert audio.output._outbound_in_flight == 0
    assert audio.output._outbound_idle.is_set()

    release.set()
    await blocker
    await audio.output._inline_send_scope.drain()
    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_inline_send_has_no_deadline_without_caller_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _BackpressuredTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            _ = chunk
            started.set()
            await release.wait()
            return True

    monkeypatch.setattr(f"{_MODULE}.SESSION_INLINE_SEND_TIMEOUT_S", 0.02)
    audio, state = make_audio(transport=_BackpressuredTransport())
    audio.output.start()

    inline = asyncio.create_task(audio.output.try_send_first_audio_inline(_make_chunk()))
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0.04)

    assert not inline.done()
    assert audio.output._outbound_in_flight == 1

    release.set()
    assert await asyncio.wait_for(inline, timeout=1) is True
    assert audio.output._outbound_in_flight == 0
    assert audio.output._outbound_idle.is_set()

    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_inline_send_keeps_turn_when_shield_task_starts_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_turn = TurnContext(turn_id="original", cancel_token=CancelToken())
    next_turn = TurnContext(turn_id="next", cancel_token=CancelToken())
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport, current_turn=original_turn)
    hold_active = asyncio.Event()
    active_task = asyncio.create_task(hold_active.wait())
    audio.output._outbound_task = active_task

    real_create_task = asyncio.create_task
    child_created = asyncio.Event()
    release_child = asyncio.Event()

    def _delayed_create_task(coro, *, name=None, **kwargs):
        async def _run_later():
            child_created.set()
            await release_child.wait()
            return await coro

        return real_create_task(_run_later(), name=name, **kwargs)

    monkeypatch.setattr(
        "easycat.session._audio_output.asyncio.create_task",
        _delayed_create_task,
    )
    chunk = _make_chunk()
    inline = real_create_task(audio.output.try_send_first_audio_inline(chunk))

    try:
        await asyncio.wait_for(child_created.wait(), timeout=1)
        state["current_turn"] = next_turn
        release_child.set()

        assert await asyncio.wait_for(inline, timeout=1) is True
        assert chunk._easycat_turn_ref is original_turn
        assert chunk._easycat_turn_id == "original"
        audio_outs = [evt for evt in state["emitted"] if isinstance(evt, AudioOut)]
        assert [evt.turn_id for evt in audio_outs] == ["original"]
    finally:
        release_child.set()
        if not inline.done():
            inline.cancel()
            with pytest.raises(asyncio.CancelledError):
                await inline
        active_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active_task
        audio.output._outbound_task = None


@pytest.mark.asyncio
async def test_dequeued_chunk_is_claimed_before_waiting_for_send_lock():
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    release_second = asyncio.Event()

    class _ContendedTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            if not self.sent:
                first_started.set()
                await release_first.wait()
            else:
                second_started.set()
                await release_second.wait()
            self.sent.append(chunk)
            return True

    transport = _ContendedTransport()
    audio, state = make_audio(transport=transport)
    audio.output.start()

    inline = asyncio.create_task(
        audio.output.try_send_first_audio_inline(_make_chunk(byte_value=1))
    )
    await asyncio.wait_for(first_started.wait(), timeout=1)
    await audio.output._outbound_queue.put(_make_chunk(byte_value=2))
    for _ in range(20):
        if state["queue"].empty() and audio.output._outbound_in_flight == 2:
            break
        await asyncio.sleep(0)

    # The inline send holds the lock; the drain has dequeued the second chunk.
    # Both must count as in flight before either transport send completes.
    assert state["queue"].empty()
    assert audio.output._outbound_in_flight == 2
    assert not audio.output._outbound_idle.is_set()

    release_first.set()
    assert await asyncio.wait_for(inline, timeout=1) is True
    await asyncio.wait_for(second_started.wait(), timeout=1)
    assert audio.output._outbound_in_flight == 1
    assert not audio.output._outbound_idle.is_set()

    release_second.set()
    await audio.output.await_drain(timeout=1)
    assert len(transport.sent) == 2

    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_dequeued_chunk_keeps_turn_while_waiting_for_send_lock() -> None:
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class _ContendedTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            if not self.sent:
                first_started.set()
                await release_first.wait()
            self.sent.append(chunk)
            return True

    original_turn = TurnContext(turn_id="original", cancel_token=CancelToken())
    next_turn = TurnContext(turn_id="next", cancel_token=CancelToken())
    transport = _ContendedTransport()
    audio, state = make_audio(transport=transport, current_turn=original_turn)
    audio.output.start()
    first = _make_chunk(byte_value=1)
    second = _make_chunk(byte_value=2)

    inline = asyncio.create_task(audio.output.try_send_first_audio_inline(first))
    try:
        await asyncio.wait_for(first_started.wait(), timeout=1)
        await audio.output._outbound_queue.put(second)
        for _ in range(20):
            if state["queue"].empty() and audio.output._outbound_in_flight == 2:
                break
            await asyncio.sleep(0)

        assert state["queue"].empty()
        assert audio.output._outbound_in_flight == 2
        state["current_turn"] = next_turn
        release_first.set()

        assert await asyncio.wait_for(inline, timeout=1) is True
        await audio.output.await_drain(timeout=1)
        assert second._easycat_turn_ref is original_turn
        assert second._easycat_turn_id == "original"
        audio_outs = [evt for evt in state["emitted"] if isinstance(evt, AudioOut)]
        assert [evt.turn_id for evt in audio_outs] == ["original", "original"]
    finally:
        release_first.set()
        state["running"] = False
        await audio.output.stop()


@pytest.mark.asyncio
async def test_playback_mark_emitted_after_byte_interval():
    transport = _AckTransport()
    turn = TurnContext(turn_id="t", cancel_token=CancelToken())
    audio, state = make_audio(transport=transport, current_turn=turn)
    state["running"] = False
    # Lower the interval so a single chunk crosses it.
    audio.output._playback_mark_bytes_interval = 100

    big_chunk = _make_chunk(n_samples=200)  # 400 bytes
    turn.bytes_since_last_mark = 0

    # Drain manually exercises the delivery path.
    await audio.output._outbound_queue.put(big_chunk)
    await audio.output._drain_outbound_audio()

    # bytes_since_last_mark grows in record_audio_sent inside the turn
    # context; here we check that it emitted at least one mark.
    assert len(transport.marks) >= 1


@pytest.mark.asyncio
async def test_on_playback_ack_records_byte_position():
    turn = TurnContext(turn_id="t", cancel_token=CancelToken())
    turn.playback_mark_to_bytes["m1"] = 1234
    audio, _ = make_audio(current_turn=turn)

    audio.output.on_playback_ack(PlaybackMarkAck(mark_name="m1"))

    assert "m1" not in turn.playback_mark_to_bytes
    assert turn.playback_ack_log
    assert turn.playback_ack_log[-1][1] == 1234


@pytest.mark.asyncio
async def test_on_playback_ack_retired_mark_records_no_byte_position():
    """A mark retired locally (Telnyx after a clear) confirms no playback."""
    turn = TurnContext(turn_id="t", cancel_token=CancelToken())
    turn.playback_mark_to_bytes["m0"] = 1000
    turn.playback_mark_to_bytes["m1"] = 4000
    audio, _ = make_audio(current_turn=turn)

    audio.output.on_playback_ack(PlaybackMarkAck(mark_name="m0"))
    audio.output.on_playback_ack(PlaybackMarkAck(mark_name="m1", retired=True))

    assert "m1" not in turn.playback_mark_to_bytes
    assert [position for _, position in turn.playback_ack_log] == [1000]


@pytest.mark.asyncio
async def test_on_playback_ack_unknown_mark_is_noop():
    turn = TurnContext(turn_id="t", cancel_token=CancelToken())
    audio, _ = make_audio(current_turn=turn)

    audio.output.on_playback_ack(PlaybackMarkAck(mark_name="unknown"))

    assert not turn.playback_ack_log


@pytest.mark.asyncio
async def test_gated_replay_enqueues_chunks_and_transitions_to_bot_speaking():
    audio, state = make_audio()
    chunk1 = _make_chunk(byte_value=1)
    chunk2 = _make_chunk(byte_value=2)
    events = [TTSAudio(chunk=chunk1), TTSAudio(chunk=chunk2)]

    await audio.output.gated_replay(events)

    assert state["tm"].state == TurnManagerState.BOT_SPEAKING
    assert state["queue"].qsize() == 2
    assert audio.output._replay_chunks_pending == 2


@pytest.mark.asyncio
async def test_cutting_off_a_gated_replay_forgets_its_chunks():
    """Otherwise the next reply would count as the end of that replay."""
    session = Session(_full_config())
    output = session._audio_output

    await output.gated_replay([TTSAudio(chunk=_make_chunk())])
    assert output._replay_chunks_pending == 1
    await session.cancel_tts_playback()

    assert output._replay_chunks_pending == 0


@pytest.mark.asyncio
async def test_gated_replay_overflow_reconciles_pending_count_after_drain():
    queue = BoundedAudioQueue(max_size=3, name="test_outbound")
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport, outbound_queue=queue)
    state["running"] = False
    events = [TTSAudio(chunk=_make_chunk(byte_value=i + 1)) for i in range(5)]

    await audio.output.gated_replay(events)

    assert state["tm"].state == TurnManagerState.BOT_SPEAKING
    assert queue.qsize() == 3
    assert queue.drops == 2
    assert audio.output._replay_chunks_pending == 5

    await audio.output._drain_outbound_audio()
    await audio.output._runtime_scope.drain("gated_replay_playout")

    assert len(transport.sent) == 3
    assert queue.empty()
    assert audio.output._replay_chunks_pending == 0
    assert state["tm"].state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_gated_replay_tally_survives_a_send_completing_mid_enqueue():
    """A concurrent send completion must not zero the tally mid-enqueue (gh 1007).

    ``gated_replay`` claims the tally for the whole batch before it awaits
    ``bot_started_speaking()``, whose ``BotStartedSpeaking`` emit suspends —
    and the chunks are only queued afterwards.  A ``_finish_outbound_send``
    landing in that window (drain-loop ``finally``, or the inline first-frame
    release used for greeting/hold audio) used to observe "tally > 0 and queue
    empty", reconcile the tally to zero, and fire ``bot_stopped_speaking``.
    The turn manager then sat in IDLE while replay audio was still to play, so
    caller speech during replay took the new-turn path instead of barge-in.
    """
    audio, state = make_audio()
    observed: dict = {}

    async def _finish_a_send_during_the_emit(_event: BotStartedSpeaking) -> None:
        observed["tally"] = audio.output._replay_chunks_pending
        observed["queue_empty"] = state["queue"].empty()
        await audio.output.finish_send(replayed_chunk=False)

    state["bus"].subscribe(BotStartedSpeaking, _finish_a_send_during_the_emit)
    # An outbound chunk is already in flight when the replay starts.
    audio.output.claim_send()

    events = [TTSAudio(chunk=_make_chunk(byte_value=i + 1)) for i in range(3)]
    await audio.output.gated_replay(events)

    # The window really was exercised: tally claimed, nothing queued yet.
    assert observed == {"tally": 3, "queue_empty": True}
    # ...and it left the replay accounting intact.
    assert audio.output._replay_chunks_pending == 3
    assert state["queue"].qsize() == 3
    assert state["tm"].state == TurnManagerState.BOT_SPEAKING
    assert not [evt for evt in state["emitted"] if isinstance(evt, BotStoppedSpeaking)]

    # The replay still completes normally once the chunks drain.
    state["running"] = False
    await audio.output._drain_outbound_audio()
    await audio.output._runtime_scope.drain("gated_replay_playout")

    assert audio.output._replay_chunks_pending == 0
    assert state["tm"].state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_gated_replay_reconciles_when_the_enqueue_is_abandoned():
    """An enqueue that fails before queuing must not strand BOT_SPEAKING.

    The enqueue guard suppresses the ``_finish_outbound_send``
    reconciliation, so if ``bot_started_speaking()`` raises (or the caller is
    cancelled) before any chunk is queued, there is no queued chunk left to
    drain and clear the claimed tally. Without a reconciliation on the way
    out, the session sits in BOT_SPEAKING forever and treats the next caller
    utterance as barge-in.
    """
    audio, state = make_audio()
    stopped: list[BotStoppedSpeaking] = []
    state["bus"].subscribe(BotStoppedSpeaking, stopped.append)

    tm = state["tm"]
    await tm.bot_started_speaking()
    assert tm.state == TurnManagerState.BOT_SPEAKING

    # ``already_replaying`` is True, so the failure has to come from the
    # enqueue itself rather than from ``bot_started_speaking()``.
    async def _failing_put(_chunk) -> None:
        raise RuntimeError("queue unavailable")

    state["queue"].put = _failing_put  # type: ignore[method-assign]

    events = [TTSAudio(chunk=_make_chunk(byte_value=i + 1)) for i in range(3)]
    with pytest.raises(RuntimeError, match="queue unavailable"):
        await audio.output.gated_replay(events)

    assert audio.output._replay_enqueue_depth == 0
    assert audio.output._replay_chunks_pending == 0
    assert state["tm"].state == TurnManagerState.IDLE
    assert len(stopped) == 1


@pytest.mark.asyncio
async def test_gated_replay_reconciles_when_cancelled_before_enqueue():
    """Cancellation mid-``bot_started_speaking`` must clear the claimed tally."""
    audio, state = make_audio()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_started_speaking(_event) -> None:
        started.set()
        await release.wait()

    state["bus"].subscribe(BotStartedSpeaking, _slow_started_speaking)

    events = [TTSAudio(chunk=_make_chunk(byte_value=i + 1)) for i in range(3)]
    task = asyncio.create_task(audio.output.gated_replay(events))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert audio.output._replay_chunks_pending == 3
    assert state["queue"].empty()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert audio.output._replay_enqueue_depth == 0
    assert audio.output._replay_chunks_pending == 0
    release.set()


@pytest.mark.asyncio
async def test_gated_replay_overflow_reconciles_when_non_replay_chunk_drains_last():
    queue = BoundedAudioQueue(max_size=3, name="test_outbound")
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport, outbound_queue=queue)
    state["running"] = False
    events = [TTSAudio(chunk=_make_chunk(byte_value=i + 1)) for i in range(5)]

    await audio.output.gated_replay(events)
    live_chunk = _make_chunk(byte_value=99)
    await queue.put(live_chunk)

    assert state["tm"].state == TurnManagerState.BOT_SPEAKING
    assert queue.qsize() == 3
    assert queue.drops == 3
    assert audio.output._replay_chunks_pending == 5

    await audio.output._drain_outbound_audio()
    await audio.output._runtime_scope.drain("gated_replay_playout")

    assert transport.sent[-1] is live_chunk
    assert queue.empty()
    assert audio.output._replay_chunks_pending == 0
    assert state["tm"].state == TurnManagerState.IDLE


@pytest.mark.asyncio
async def test_on_audio_delivered_emits_audio_out():
    turn = TurnContext(turn_id="t", cancel_token=CancelToken())
    audio, state = make_audio(current_turn=turn)
    chunk = _make_chunk()

    await audio.output.on_audio_delivered(
        TransportAudioDelivered(chunk=chunk, turn_ref=turn),
    )

    audio_outs = [evt for evt in state["emitted"] if isinstance(evt, AudioOut)]
    assert len(audio_outs) == 1
    assert audio_outs[0].turn_id == "t"


@pytest.mark.asyncio
async def test_start_outbound_tracks_and_drains_task():
    journal = InMemoryRingBuffer(capacity=64)
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport, journal=journal)
    state["running"] = False

    await audio.output._outbound_queue.put(_make_chunk(byte_value=5))
    task = audio.output.start()
    assert audio.output.task is task
    assert task in state["runtime_scope"].tasks("audio_outbound_drain")

    await task
    await audio.output.stop()

    assert transport.sent
    assert audio.output.task is None
    assert not state["runtime_scope"].tasks("audio_outbound_drain")
    records = [
        record
        for record in journal.read()
        if record.data.get("task_name") == "audio_outbound_drain"
    ]
    assert [record.name for record in records] == ["task_scheduled", "task_completed"]


@pytest.mark.asyncio
async def test_await_drain_returns_immediately_when_queue_empty():
    audio, _ = make_audio()
    # No outbound task started; must return immediately.
    await audio.output.await_drain(timeout=0.1)


@pytest.mark.asyncio
async def test_stop_outbound_when_no_task_is_noop():
    audio, _ = make_audio()
    await audio.output.stop()
    assert audio.output.task is None


@pytest.mark.asyncio
async def test_await_drain_waits_for_in_flight_send():
    release = asyncio.Event()

    class _SlowTransport(_FakeTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            await release.wait()
            self.sent.append(chunk)
            return True

    transport = _SlowTransport()
    audio, state = make_audio(transport=transport)

    await audio.output._outbound_queue.put(_make_chunk(byte_value=9))
    audio.output.start()
    # Let the drain task dequeue the chunk and block inside send_audio.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Queue is empty but the chunk is still in flight: await_drain must
    # not return until the send completes (it will time out here).
    await audio.output.await_drain(timeout=0.05)
    assert len(transport.sent) == 0  # still in flight, send_audio blocked

    # Releasing the send lets the in-flight chunk land and drain to idle.
    release.set()
    await audio.output.await_drain(timeout=1.0)
    assert len(transport.sent) == 1

    state["running"] = False
    await audio.output.stop()


@pytest.mark.asyncio
async def test_await_drain_extends_playout_deadline_beyond_fixed_timeout(monkeypatch):
    """Issue G.

    The local output queue can buffer far more than the fixed ``timeout``
    seconds of audio, so ``await_drain`` must derive its playout deadline from
    the transport's reported ``pending_playout_ms`` instead of bailing after the
    fixed ``timeout`` while the speaker buffer is still draining.

    A fake monotonic clock keeps the test deterministic and fast: no real
    multi-second sleep occurs.
    """

    class _Clock:
        def __init__(self, start: float) -> None:
            self.now = start

        def time(self) -> float:
            return self.now

    clock = _Clock(1000.0)
    start = clock.now
    # Backlog (5s) far exceeds the 2s fixed timeout; the speaker buffer reports
    # drained only once the (fake) clock passes 4s — past the fixed timeout.
    drain_at = start + 4.0

    class _PlayoutTransport(_FakeTransport):
        def pending_playout_ms(self) -> float:
            return 0.0 if clock.now >= drain_at else 5000.0

    transport = _PlayoutTransport()
    audio, _state = make_audio(transport=transport)

    real_sleep = asyncio.sleep

    async def _advancing_sleep(delay: float) -> None:
        clock.now += delay
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: clock)
    monkeypatch.setattr(asyncio, "sleep", _advancing_sleep)

    # No outbound task in flight and the queue is empty, so await_drain goes
    # straight to the playout wait. With the fixed-2s deadline this would bail
    # at clock.now == start + 2.0 while pending is still 5000ms; the
    # pending-derived deadline keeps waiting until the buffer truly empties.
    await audio.output.await_drain(timeout=2.0)

    # await_drain waited past the fixed 2s timeout and returned only once the
    # speaker buffer actually drained (~4s of simulated playout).
    assert transport.pending_playout_ms() == 0.0
    assert clock.now - start >= 4.0
    # ...and did not run away past the pending-derived deadline (5s + 0.5 margin).
    assert clock.now - start <= 5.5 + 0.05


@pytest.mark.asyncio
async def test_await_drain_waits_for_transport_playout_buffer():
    """A transport exposing pending_playout_ms is waited on until it empties."""

    class _PlayoutTransport(_FakeTransport):
        def __init__(self) -> None:
            super().__init__()
            self.pending_ms = 40.0

        def pending_playout_ms(self) -> float:
            return self.pending_ms

    transport = _PlayoutTransport()
    audio, state = make_audio(transport=transport)

    # No outbound work in flight and the queue is empty, but the local speaker
    # buffer still reports pending audio: await_drain must not return early.
    audio.output.start()
    state["running"] = False
    await asyncio.sleep(0)

    # Playout buffer never empties within the window: bounded by the timeout.
    await audio.output.await_drain(timeout=0.05)
    assert transport.pending_ms == 40.0  # still pending; await_drain bailed on timeout

    # Once the speaker buffer drains, await_drain returns promptly.
    transport.pending_ms = 0.0
    await audio.output.await_drain(timeout=1.0)

    await audio.output.stop()


@pytest.mark.asyncio
async def test_await_drain_is_noop_without_playout_hook():
    """Transports lacking pending_playout_ms keep the original drained semantics."""
    transport = _FakeTransport()
    audio, state = make_audio(transport=transport)
    # No hook present: with an empty queue and nothing in flight, await_drain
    # must return immediately (strict no-op for the playout extension).
    assert not hasattr(transport, "pending_playout_ms")
    audio.output.start()
    state["running"] = False
    await asyncio.sleep(0)

    await audio.output.await_drain(timeout=0.05)

    await audio.output.stop()


async def test_send_failure_is_reported_once_and_later_audio_is_still_sent():
    transport = _FakeTransport()
    send = transport.send_audio
    failures = iter([True, True, False])

    async def _flaky_send(chunk):
        if next(failures):
            raise ConnectionError("socket write failed")
        return await send(chunk)

    transport.send_audio = _flaky_send
    audio, state = make_audio(transport=transport)
    chunks = [_make_chunk(byte_value=i + 1) for i in range(3)]

    audio.output.start()
    for chunk in chunks:
        await state["queue"].put(chunk)
    async with asyncio.timeout(2):
        await audio.output.await_drain()
    await audio.output.stop()

    errors = [event for event in state["emitted"] if isinstance(event, Error)]
    assert [(event.stage, str(event.exception)) for event in errors] == [
        (ErrorStage.TTS, "socket write failed")
    ]
    assert transport.sent == chunks[2:]
