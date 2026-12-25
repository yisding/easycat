"""The gate that holds back the opener until EasyCat knows who answered the call."""

from __future__ import annotations

import asyncio

import pytest

from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import (
    CallAnswered,
    EventBus,
    TTSAudio,
    VoicemailDetected,
)
from easycat.telephony.call_state import (
    ClassificationGate,
    OutboundCallState,
    OutboundCallStateMachine,
)


def _speech(data: bytes = b"\x00" * 100) -> TTSAudio:
    return TTSAudio(
        chunk=AudioChunk(
            data=data, format=AudioFormat(sample_rate=16000, channels=1, sample_width=2)
        )
    )


class TestClassificationGate:
    async def test_gate_buffers_agent_tts_during_classifying(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0)
        gate.start()
        try:
            gate.close()
            await bus.emit(_speech())
            assert len(gate.buffer) == 1
            assert gate.is_buffering
        finally:
            gate.stop()

    async def test_stale_timeout_cannot_mutate_reopened_gate(self) -> None:
        bus = EventBus()
        replay_started = asyncio.Event()
        release_replay = asyncio.Event()
        replay_completed = asyncio.Event()
        gate = ClassificationGate(bus, enabled=True, timeout_s=0)

        async def _replay(_events: list[TTSAudio]) -> None:
            replay_started.set()
            await release_replay.wait()
            replay_completed.set()

        gate.set_flush_async_callback(_replay)
        gate.start()
        old_timeout: asyncio.Task[None] | None = None
        try:
            gate.close()
            old_timeout = gate._timeout_task
            assert old_timeout is not None
            await bus.emit(_speech(b"old"))
            await asyncio.wait_for(replay_started.wait(), timeout=1)

            gate.stop()
            gate._timeout_s = 60
            gate.start()
            gate.close()
            new_event = _speech(b"new")
            await bus.emit(new_event)

            release_replay.set()
            await asyncio.gather(old_timeout, return_exceptions=True)

            assert old_timeout.cancelled()
            assert not replay_completed.is_set()
            assert gate.is_buffering
            assert gate.buffer == [new_event]
            assert gate._started
        finally:
            release_replay.set()
            gate.stop()
            if old_timeout is not None:
                await asyncio.gather(old_timeout, return_exceptions=True)

    async def test_gate_overflow_drops_newest_preserving_opener_start(self) -> None:
        bus = EventBus()
        # Small timeout -> small buffer cap (50 frames/s * 1s floor = 50).
        gate = ClassificationGate(bus, enabled=True, timeout_s=0.5)
        gate.start()
        try:
            gate.close()
            cap = gate._buffer_max
            # Emit one extra frame beyond capacity.
            for i in range(cap + 5):
                await bus.emit(_speech(bytes([i % 256]) * 100))
            buf = gate.buffer
            assert len(buf) == cap
            # The first (oldest) frame survives so the opener start is intact.
            assert buf[0].chunk.data[0] == 0
        finally:
            gate.stop()

    async def test_release_flushes_the_buffer_and_opens_the_gate(self) -> None:
        bus = EventBus()
        flushed: list[list[TTSAudio]] = []

        async def flush(events: list[TTSAudio]) -> None:
            flushed.append(events)

        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0)
        gate.set_flush_async_callback(flush)
        gate.start()
        try:
            gate.close()
            await bus.emit(_speech())
            assert len(gate.buffer) == 1
            released = await gate.release()
            assert len(released) == 1
            assert not gate.is_buffering
            assert len(flushed) == 1
        finally:
            gate.stop()

    async def test_gate_releases_on_timeout(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=0.05)
        gate.start()
        try:
            gate.close()
            await bus.emit(_speech())
            assert gate.is_buffering
            await asyncio.sleep(0.3)
            assert not gate.is_buffering
            assert len(gate.buffer) == 0  # Flushed.
        finally:
            gate.stop()

    async def test_timeout_replay_survives_concurrent_gate_release(self) -> None:
        bus = EventBus()
        replay_started = asyncio.Event()
        release_replay = asyncio.Event()
        replay_finished = asyncio.Event()
        replayed: list[list[TTSAudio]] = []
        gate = ClassificationGate(bus, enabled=True, timeout_s=0)

        async def _replay(events: list[TTSAudio]) -> None:
            replayed.append(events)
            replay_started.set()
            await release_replay.wait()
            replay_finished.set()

        gate.set_flush_async_callback(_replay)
        gate.start()
        timeout_task: asyncio.Task[None] | None = None
        try:
            gate.close()
            timeout_task = gate._tasks.tasks()[0]
            event = _speech()
            await bus.emit(event)
            await asyncio.wait_for(replay_started.wait(), timeout=1)

            # A classification signal arriving during replay opens the gate.
            # It must not cancel the timeout task after that task dequeued the
            # only copy of the opener audio.
            releasing = asyncio.create_task(gate.release())
            await asyncio.sleep(0)
            release_replay.set()
            await asyncio.wait_for(replay_finished.wait(), timeout=1)
            await releasing

            assert [batch for batch in replayed if batch] == [[event]]
            assert not timeout_task.cancelled()
        finally:
            release_replay.set()
            gate.stop()
            if timeout_task is not None:
                await asyncio.gather(timeout_task, return_exceptions=True)

    async def test_reclosing_gate_replaces_existing_timeout(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0)
        gate.start()
        try:
            gate.close()
            first_epoch = gate._timeout_epoch.capture()
            first_timeout = gate._tasks.tasks()[0]

            gate.close()
            second_epoch = gate._timeout_epoch.capture()
            second_timeout = gate._tasks.tasks()[0]
            await asyncio.sleep(0)

            assert not first_epoch.is_current()
            assert second_epoch.is_current()
            assert first_timeout.cancelled()
            assert second_timeout is not first_timeout
            assert gate._tasks.active("classification_gate_timeout")
        finally:
            gate.stop()

        assert gate._tasks.empty

    async def test_the_second_release_has_nothing_left(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0)
        gate.start()
        try:
            gate.close()
            await bus.emit(_speech())
            await gate.release()
            assert not gate.is_buffering
            # Second release is a no-op.
            second = await gate.release()
            assert len(second) == 0
        finally:
            gate.stop()

    async def test_gate_hold_audio_plays(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0, hold_audio="hold.wav")
        played: list[str] = []
        gate.set_hold_audio_callback(played.append)
        gate.start()
        try:
            assert played == []
            gate.close()
            assert played == ["hold.wav"]
        finally:
            gate.stop()

    async def test_gate_flushes_empty_buffer_to_stop_hold_audio(self) -> None:
        """An early classification still needs the flush callback's cleanup."""
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0, hold_audio="hold.wav")
        flushed: list[list[TTSAudio]] = []

        async def _flush(events: list[TTSAudio]) -> None:
            flushed.append(events)

        gate.set_flush_async_callback(_flush)
        gate.start()
        try:
            gate.close()
            await gate.release()

            assert flushed == [[]]
            assert not gate.is_buffering
        finally:
            gate.stop()

    @pytest.mark.parametrize("failure_type", [RuntimeError, asyncio.CancelledError])
    async def test_gate_opens_when_async_flush_fails(
        self,
        failure_type: type[BaseException],
    ) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=60)

        async def _fail_flush(_events: list[TTSAudio]) -> None:
            raise failure_type("flush failed")

        gate.set_flush_async_callback(_fail_flush)
        gate.start()
        try:
            gate.close()
            await bus.emit(_speech(b"buffered"))

            with pytest.raises(failure_type, match="flush failed"):
                await gate.release()

            assert not gate.is_buffering
            assert not gate._started
            assert gate.buffer == []
            await bus.emit(_speech(b"future"))
            assert gate.buffer == []
        finally:
            gate.stop()

    async def test_timeout_failure_still_opens_gate_and_releases_ownership(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=0)

        async def _fail_flush(_events: list[TTSAudio]) -> None:
            raise RuntimeError("timeout flush failed")

        gate.set_flush_async_callback(_fail_flush)
        gate.start()
        try:
            gate.close()
            timeout_task = gate._timeout_task
            assert timeout_task is not None

            result = await asyncio.gather(timeout_task, return_exceptions=True)

            assert len(result) == 1
            assert isinstance(result[0], RuntimeError)
            assert str(result[0]) == "timeout flush failed"
            assert not gate.is_buffering
            assert not gate._started
            assert not gate._tasks.active("classification_gate_timeout")
        finally:
            gate.stop()

    async def test_gate_disabled_no_buffering(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=False)
        gate.start()
        try:
            gate.close()
            await bus.emit(_speech())
            assert len(gate.buffer) == 0
            assert not gate.is_buffering
        finally:
            gate.stop()

    async def test_gate_no_buffering_after_classifying(self) -> None:
        bus = EventBus()
        gate = ClassificationGate(bus, enabled=True, timeout_s=5.0)
        gate.start()
        try:
            gate.close()
            await gate.release()
            assert not gate.is_buffering
            # After release, new TTS passes through (not buffered).
            await bus.emit(_speech())
            assert len(gate.buffer) == 0
        finally:
            gate.stop()

    async def test_gate_opens_on_classifying_to_voicemail_so_leave_message_plays(self) -> None:
        """A gate left closed would swallow the message, because VOICEMAIL has no timeout."""
        bus = EventBus()
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            classification_gate=True,
        )
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            assert sm.state == OutboundCallState.CLASSIFYING
            assert sm.gate.is_buffering
            await bus.emit(_speech())
            assert len(sm.gate.buffer) == 1

            await bus.emit(VoicemailDetected(result="machine"))
            assert sm.state == OutboundCallState.VOICEMAIL
            assert not sm.gate.is_buffering
            assert len(sm.gate.buffer) == 0

            await bus.emit(_speech(b"\x01" * 100))
            assert len(sm.gate.buffer) == 0
        finally:
            sm.stop()

    async def test_a_human_opens_the_gate_of_the_state_machine(self) -> None:
        bus = EventBus()
        sm = OutboundCallStateMachine(
            bus,
            classification_timeout_s=60,
            classification_gate=True,
            classification_gate_timeout_s=5.0,
        )
        sm.start()
        try:
            await bus.emit(CallAnswered(call_sid="CA1"))
            assert sm.state == OutboundCallState.CLASSIFYING
            assert sm.gate.is_buffering

            await bus.emit(_speech())
            assert len(sm.gate.buffer) == 1

            await bus.emit(VoicemailDetected(result="human"))
            assert sm.state == OutboundCallState.HUMAN
            assert not sm.gate.is_buffering
        finally:
            sm.stop()
