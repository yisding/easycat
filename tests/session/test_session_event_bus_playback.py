"""Session event bus and playback mark tests."""

from __future__ import annotations

import asyncio

import pytest

from easycat.audio.format import AudioChunk
from easycat.events import (
    AgentDelta,
    AgentFinal,
    AudioOut,
    CallAnswered,
    Event,
    EventBus,
    EventHandler,
    EventSubscription,
    Interruption,
    PlaybackMarkAck,
    STTFinal,
    TransportAudioDelivered,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session._session import Session
from tests.session._session_core_helpers import (
    FakePlaybackAckTransport,
    ReportingTransport,
    _full_config,
    _make_chunk,
)


@pytest.mark.asyncio
async def test_session_event_bus_accessible():
    session = Session(_full_config())
    assert session.event_bus is not None
    received: list = []
    token = session.on(STTFinal, lambda e: received.append(e))
    await session.event_bus.emit(STTFinal(text="test"))
    token.unsubscribe()
    await session.event_bus.emit(STTFinal(text="ignored"))

    assert token.active is False
    assert len(received) == 1


@pytest.mark.asyncio
async def test_session_on_accepts_a_tuple_of_event_types() -> None:
    session = Session(_full_config())
    received: list[Event] = []

    async def handler(event: Event) -> None:
        received.append(event)

    subscription = session.on((AgentDelta, AgentFinal), handler)
    events = [AgentDelta(text="hi "), AgentFinal(text="hi there")]
    for event in (*events, STTFinal(text="not subscribed")):
        await session.event_bus.emit(event)
    assert received == events

    subscription.unsubscribe()
    subscription.unsubscribe()
    for event in events:
        await session.event_bus.emit(event)
    assert received == events
    assert subscription.active is False


@pytest.mark.asyncio
async def test_session_events_include_correlation_ids():
    session = Session(_full_config())
    seen: list[TurnStarted | Interruption] = []
    session.event_bus.subscribe(TurnStarted, lambda e: seen.append(e))
    session.event_bus.subscribe(Interruption, lambda e: seen.append(e))

    await session._emit(TurnStarted())
    await session.cancel_turn(barge_in=True)

    assert seen
    for event in seen:
        assert event.session_id == session.session_id


def test_event_bus_serves_one_session() -> None:
    bus = EventBus()
    Session(_full_config(event_bus=bus, session_id="first-session"))

    with pytest.raises(ValueError, match="already belongs to session 'first-session'"):
        Session(_full_config(event_bus=bus))


def test_failed_session_construction_leaves_the_bus_free() -> None:
    class FailNextSubscriptionBus(EventBus):
        fail_next_subscription = True

        def subscribe(self, event_type: type, handler: EventHandler) -> EventSubscription:
            if self.fail_next_subscription:
                self.fail_next_subscription = False
                raise RuntimeError("subscribe failed")
            return super().subscribe(event_type, handler)

    bus = FailNextSubscriptionBus()
    with pytest.raises(RuntimeError, match="subscribe failed"):
        Session(_full_config(event_bus=bus))
    assert not any(bus._handlers.values())
    assert not any(bus._reserved_handlers.values())

    session = Session(_full_config(event_bus=bus))
    assert session.event_bus is bus


@pytest.mark.asyncio
async def test_hand_built_turn_started_installs_identity_before_public_observation() -> None:
    bus = EventBus(handler_error_policy="raise")
    observed_turn_ids: list[tuple[str, str | None]] = []

    def observe(source: str, _event: TurnStarted) -> None:
        turn = session._turn
        observed_turn_ids.append((source, turn.id if turn is not None else None))

    any_external = bus.subscribe(Event, lambda event: observe("any", event))
    external = bus.subscribe(TurnStarted, lambda event: observe("exact", event))
    session = Session(_full_config(event_bus=bus, session_id="command-session"))
    session._is_running = True
    try:
        await bus.emit(TurnStarted(session_id=session.session_id, turn_id="hand-built-turn"))

        assert session._turn is not None
        assert session._turn.id == "hand-built-turn"
        assert observed_turn_ids == [
            ("exact", "hand-built-turn"),
            ("any", "hand-built-turn"),
        ]
    finally:
        any_external.unsubscribe()
        external.unsubscribe()
        await session.stop(force=True)


@pytest.mark.asyncio
async def test_internal_voice_publication_precedes_existing_public_observers() -> None:
    bus = EventBus(handler_error_policy="raise")
    observations: list[tuple[str, str | None, bool]] = []
    public_events: list[TurnStarted] = []

    def observe(source: str, _event: TurnStarted) -> None:
        turn = session._turn
        observations.append(
            (
                source,
                turn.id if turn is not None else None,
                session._stt_committer.is_active,
            )
        )

    any_external = bus.subscribe(Event, lambda event: observe("any", event))

    def observe_exact(event: TurnStarted) -> None:
        public_events.append(event)
        observe("exact", event)

    external = bus.subscribe(TurnStarted, observe_exact)
    session = Session(_full_config(event_bus=bus, session_id="private-publication-session"))
    session._is_running = True
    try:
        await session._turn_manager.start_turn()

        assert session._turn is not None
        turn_id = session._turn.id
        assert observations == [
            ("exact", turn_id, True),
            ("any", turn_id, True),
        ]
        assert len(public_events) == 1
        assert not hasattr(public_events[0], "activity")
        assert not hasattr(public_events[0], "identity")
    finally:
        any_external.unsubscribe()
        external.unsubscribe()
        await session.stop(force=True)


@pytest.mark.asyncio
async def test_session_stop_releases_only_session_owned_event_handlers() -> None:
    bus = EventBus(handler_error_policy="raise")
    observed: list[TurnStarted] = []

    def observe(event: TurnStarted) -> None:
        observed.append(event)

    external = bus.subscribe(TurnStarted, observe)
    session = Session(
        _full_config(
            event_bus=bus,
            session_id="stopped-session",
            greeting="hello",
            journal=InMemoryRingBuffer(),
        )
    )

    await session.stop(force=True)

    assert external.active is True
    assert bus._handlers[TurnStarted] == [observe]
    assert bus._reserved_handlers.get(TurnStarted, []) == []
    for event_type in (
        PlaybackMarkAck,
        TransportAudioDelivered,
        CallAnswered,
        VADStartSpeaking,
        VADStopSpeaking,
        STTFinal,
        TurnEnded,
    ):
        assert bus._handlers[event_type] == []

    event = TurnStarted(session_id="another-session", turn_id="another-turn")
    await bus.emit(event)
    assert observed == [event]


@pytest.mark.asyncio
async def test_failed_session_stop_releases_owned_event_handlers() -> None:
    class FailingDisconnectTransport(ReportingTransport):
        async def disconnect(self) -> None:
            raise RuntimeError("disconnect failed")

    bus = EventBus(handler_error_policy="raise")
    observed: list[TurnStarted] = []

    def observe(event: TurnStarted) -> None:
        observed.append(event)

    external = bus.subscribe(TurnStarted, observe)
    session = Session(
        _full_config(
            event_bus=bus,
            session_id="failed-stop-session",
            transport=FailingDisconnectTransport(),
        )
    )

    with pytest.raises(RuntimeError, match="disconnect failed"):
        await session.stop(force=True)

    assert external.active is True
    assert bus._handlers[TurnStarted] == [observe]
    assert bus._reserved_handlers.get(TurnStarted, []) == []
    assert session._event_subscriptions == []

    late_event = TurnStarted(turn_id="late-failed-session-turn")
    await bus.emit(late_event)
    assert session._turn is None
    assert observed == [late_event]


def test_begin_turn_installs_the_turn_and_rejects_a_blank_id() -> None:
    session = Session(_full_config())

    turn = session._begin_turn("turn-harness")

    assert session._turn is turn
    assert turn.id == "turn-harness"
    with pytest.raises(ValueError, match="non-empty"):
        session._begin_turn("  ")


@pytest.mark.asyncio
async def test_playback_mark_ack_scoped_to_current_turn():
    """Playback marks are scoped to the current TurnContext.
    Each new turn has its own playback_mark_to_bytes map, so marks
    from a previous turn are naturally absent from the current turn's map."""
    transport = FakePlaybackAckTransport()
    session = Session(_full_config(transport=transport))
    # Use a small interval so a single test chunk triggers a mark.
    session._playback_mark_bytes_interval = 1

    # ── First turn ──
    first_turn = session._begin_turn("turn-first")
    await session._outbound_queue.put(_make_chunk())
    await session._audio_router._drain_outbound_audio()
    first_turn_marks = list(first_turn.playback_mark_to_bytes)
    assert len(first_turn_marks) == 1

    # ── Second turn (replaces the TurnContext) ──
    second_turn = session._begin_turn("turn-second")

    await session._outbound_queue.put(_make_chunk())
    await session._audio_router._drain_outbound_audio()
    second_turn_marks = list(second_turn.playback_mark_to_bytes)
    assert len(second_turn_marks) == 1

    # Ack for the second turn's mark works.
    session._audio_router.on_playback_ack(PlaybackMarkAck(mark_name=second_turn_marks[0]))
    assert len(second_turn.playback_ack_log) == 1
    assert second_turn.playback_ack_log[0][1] == 320


@pytest.mark.asyncio
async def test_playback_mark_ack_tracks_transport_confirmed_name():
    class CanonicalizingPlaybackAckTransport(FakePlaybackAckTransport):
        async def send_playback_mark(self, name: str | None = None) -> str:
            requested_name = name or f"mark_{len(self.playback_marks) + 1}"
            canonical_name = f"canonical::{requested_name}"
            self.playback_marks.append(canonical_name)
            return canonical_name

    transport = CanonicalizingPlaybackAckTransport()
    session = Session(_full_config(transport=transport))
    session._playback_mark_bytes_interval = 1
    turn = session._begin_turn("test-turn")

    await session._outbound_queue.put(_make_chunk())
    await session._audio_router._drain_outbound_audio()

    canonical_mark = transport.playback_marks[-1]
    session._audio_router.on_playback_ack(PlaybackMarkAck(mark_name=canonical_mark))

    assert len(turn.playback_ack_log) == 1
    assert turn.playback_ack_log[0][1] == 320


@pytest.mark.asyncio
async def test_trailing_playback_mark_emitted_while_session_running():
    transport = FakePlaybackAckTransport()
    session = Session(_full_config(transport=transport))
    session._playback_mark_bytes_interval = 10_000

    await session.start()
    try:
        session._begin_turn("test-turn")
        await session._outbound_queue.put(_make_chunk())

        await asyncio.wait_for(transport.playback_mark_sent.wait(), timeout=1.0)

        assert len(transport.playback_marks) == 1
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_trailing_playback_mark_flushed_after_speaking_turn_already_drained():
    transport = FakePlaybackAckTransport()
    session = Session(_full_config(transport=transport))
    session._audio_router._playback_mark_bytes_interval = 10_000

    await session.start()
    try:
        turn = session._begin_turn("test-turn")
        await session._turn_manager.bot_started_speaking()
        await session._outbound_queue.put(_make_chunk())

        def drained_without_mark() -> bool:
            return (
                turn.bytes_since_last_mark > 0
                and session._outbound_queue.empty()
                and session._audio_router._outbound_in_flight == 0
            )

        for _ in range(100):
            if drained_without_mark():
                break
            await asyncio.sleep(0.01)

        assert drained_without_mark()
        assert transport.playback_marks == []

        await session._tts_scheduler.finalize_speaking_turn(turn)

        assert len(transport.playback_marks) == 1
        assert turn.bytes_since_last_mark == 0
        assert list(turn.playback_mark_to_bytes.values()) == [320]
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_trailing_playback_mark_not_flushed_for_replaced_turn():
    transport = FakePlaybackAckTransport()
    session = Session(_full_config(transport=transport))
    session._audio_router._playback_mark_bytes_interval = 10_000

    await session.start()
    try:
        old_turn = session._begin_turn("old-turn")
        await session._turn_manager.bot_started_speaking()
        await session._outbound_queue.put(_make_chunk())

        def old_turn_drained_without_mark() -> bool:
            return (
                old_turn.bytes_since_last_mark > 0
                and session._outbound_queue.empty()
                and session._audio_router._outbound_in_flight == 0
            )

        for _ in range(100):
            if old_turn_drained_without_mark():
                break
            await asyncio.sleep(0.01)

        assert old_turn_drained_without_mark()
        assert transport.playback_marks == []

        new_turn = session._begin_turn("new-turn")

        await session._tts_scheduler.finalize_speaking_turn(old_turn)

        assert transport.playback_marks == []
        assert old_turn.bytes_since_last_mark == 320
        assert session._turn is new_turn
    finally:
        await session.stop()


@pytest.mark.asyncio
async def test_buffered_transport_delivery_is_counted_only_after_report() -> None:
    transport = ReportingTransport()
    session = Session(_full_config(transport=transport))
    turn = session._begin_turn("test-turn")
    seen: list[AudioOut] = []
    session.event_bus.subscribe(AudioOut, lambda event: seen.append(event))

    chunk = _make_chunk()
    await session._outbound_queue.put(chunk)
    await session._audio_router._drain_outbound_audio()

    assert transport.sent == [chunk]
    assert turn.audio_bytes_sent == 0
    assert seen == []

    await session.event_bus.emit(
        TransportAudioDelivered(
            chunk=chunk,
            turn_id=turn.id,
            turn_ref=turn,
        )
    )

    assert turn.audio_bytes_sent == len(chunk.data)
    assert len(seen) == 1
    assert seen[0].chunk is chunk
    assert seen[0].turn_id == "test-turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("stamped", [False, True])
async def test_buffered_transport_delivery_reaches_audio_out_with_its_session(
    stamped: bool,
) -> None:
    session = Session(_full_config(transport=ReportingTransport()))
    turn = session._begin_turn("test-turn")
    seen: list[AudioOut] = []
    session.event_bus.subscribe(AudioOut, seen.append)
    chunk = _make_chunk(16)

    await session.event_bus.emit(
        TransportAudioDelivered(
            chunk=chunk,
            session_id=session.session_id if stamped else None,
            turn_id=turn.id,
            turn_ref=turn,
        )
    )

    assert turn.audio_bytes_sent == len(chunk.data)
    assert [(event.session_id, event.turn_id) for event in seen] == [
        (session.session_id, "test-turn")
    ]


@pytest.mark.asyncio
async def test_buffered_transport_delivery_unscoped_falls_back_to_active_turn() -> None:
    # A custom reporting transport on a private (single-session) bus may emit
    # a bare TransportAudioDelivered with no session_id/turn_id/turn_ref. That
    # fully-unscoped callback must still count bytes against the active turn
    # and emit exactly one AudioOut — otherwise older reporting transports
    # regress to silently dropping buffered-playback accounting.
    session = Session(_full_config(transport=ReportingTransport()))
    turn = session._begin_turn("test-turn")

    seen: list[AudioOut] = []
    session.event_bus.subscribe(AudioOut, lambda event: seen.append(event))

    chunk = _make_chunk(16)
    await session.event_bus.emit(TransportAudioDelivered(chunk=chunk))

    assert turn.audio_bytes_sent == len(chunk.data)
    assert len(seen) == 1
    assert seen[0].chunk is chunk
    assert seen[0].turn_id == "test-turn"


@pytest.mark.asyncio
async def test_buffered_audio_of_an_earlier_turn_does_not_count_for_the_current_one() -> None:
    session = Session(_full_config(transport=ReportingTransport()))
    current = session._begin_turn("current")
    seen: list[AudioOut] = []
    session.event_bus.subscribe(AudioOut, seen.append)

    await session.event_bus.emit(
        TransportAudioDelivered(
            chunk=_make_chunk(16), session_id=session.session_id, turn_id="earlier"
        )
    )

    assert current.audio_bytes_sent == 0
    assert [event.turn_id for event in seen] == ["earlier"]


@pytest.mark.asyncio
async def test_buffered_transport_delivery_unscoped_idle_session_is_dropped() -> None:
    session = Session(_full_config(transport=ReportingTransport()))

    seen: list[AudioOut] = []
    session.event_bus.subscribe(AudioOut, lambda event: seen.append(event))

    await session.event_bus.emit(TransportAudioDelivered(chunk=_make_chunk(16)))

    assert seen == []


@pytest.mark.asyncio
async def test_failed_send_does_not_emit_audio_out_or_count_bytes() -> None:
    class RejectingTransport(FakePlaybackAckTransport):
        async def send_audio(self, chunk: AudioChunk) -> bool:
            return False

    transport = RejectingTransport()
    session = Session(_full_config(transport=transport))
    session._playback_mark_bytes_interval = 1
    turn = session._begin_turn("test-turn")
    seen: list[AudioOut] = []
    session.event_bus.subscribe(AudioOut, lambda event: seen.append(event))

    await session._outbound_queue.put(_make_chunk())
    await session._audio_router._drain_outbound_audio()

    assert turn.audio_bytes_sent == 0
    assert turn.bytes_since_last_mark == 0
    assert transport.playback_marks == []
    assert seen == []
