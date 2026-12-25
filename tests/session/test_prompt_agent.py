"""``prompt_agent()``: a turn that the application starts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.cancel import CancelToken
from easycat.events import (
    AgentDelta,
    AgentFinal,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Event,
    ToolCallDelta,
    ToolCallResult,
    ToolCallStarted,
    TurnEnded,
    TurnStarted,
)
from easycat.journal import InMemoryRingBuffer
from easycat.session.turn_manager import TurnManagerState
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeSTT, FakeTransport, FakeTTS
from tests.session._session_streaming_helpers import (
    ContextCapturingBridge,
    make_voice_session,
)


async def test_prompt_agent_runs_journaled_spoken_turn():
    bridge = ContextCapturingBridge(response_prefix="app")
    tts = FakeTTS()
    transport = FakeTransport()
    journal = InMemoryRingBuffer(capacity=1000)
    session = make_voice_session(
        bridge, transport=transport, stt=FakeSTT(transcript=""), tts=tts, journal=journal
    )
    lifecycle: list[Event] = []
    for event_type in (TurnStarted, AgentFinal, BotStartedSpeaking, BotStoppedSpeaking):
        session.event_bus.subscribe(event_type, lifecycle.append)

    await session.start()
    try:
        response = await session.prompt_agent("Switch to message capture.")
    finally:
        await session.stop(force=True)

    assert response == "app:Follow the application instruction above."
    assert tts.synthesized_texts == ["app:Follow the application instruction above."]
    assert transport.sent
    assert any(
        item["role"] == "system" and "Switch to message capture." in item["content"]
        for item in bridge.contexts[0]
    )
    assert [type(event) for event in lifecycle] == [
        TurnStarted,
        BotStartedSpeaking,
        AgentFinal,
        BotStoppedSpeaking,
    ]
    stage_records = [
        record
        for record in journal.read()
        if record.name in ("stage_start", "stage_complete") and record.data.get("stage") == "agent"
    ]
    assert [record.name for record in stage_records] == ["stage_start", "stage_complete"]
    assert stage_records[0].turn_id is not None
    assert stage_records[0].turn_id == stage_records[1].turn_id


async def test_spoken_prompt_agent_recovers_playback_after_replacement_cutoff():
    bridge = ContextCapturingBridge(response_prefix="app")
    tts = FakeTTS()
    session = make_voice_session(bridge, tts=tts)

    await session.start()
    try:
        # A replacement conflict suppresses playback for the rest of its turn;
        # the next spoken application turn must speak again.
        await session._cancellation.cut_off_tts_for_text_replacement()
        assert session._tts_scheduler.is_playback_suppressed
        response = await session.prompt_agent("Switch to message capture.")
    finally:
        await session.stop(force=True)

    assert response == "app:Follow the application instruction above."
    assert tts.synthesized_texts == ["app:Follow the application instruction above."]


async def test_system_prompt_stays_out_of_user_history_on_follow_up():
    bridge = ContextCapturingBridge()
    session = make_voice_session(bridge)

    await session.prompt_agent("Keep answers concise.", speak=False)
    await session.prompt_agent("What is the status?", role="user", speak=False)

    assert bridge.inputs[0].role == "system"
    assert bridge.inputs[0].text == "Follow the application instruction above."
    assert any(
        item["role"] == "system" and "Keep answers concise." in item["content"]
        for item in bridge.contexts[0]
    )
    assert all(
        not (item["role"] == "user" and "Keep answers concise." in item["content"])
        for context in bridge.contexts
        for item in context
    )
    assert bridge.contexts[1] == []


async def test_system_prompt_rejects_plain_async_run_agent_explicitly():
    class PlainAgent:
        async def run(self, text: str) -> str:
            return text.upper()

    session = make_voice_session(PlainAgent())

    with pytest.raises(ValueError, match="plain async run"):
        await session.prompt_agent("System instruction.", speak=False)

    assert await session.prompt_agent("user message", role="user", speak=False) == "USER MESSAGE"


class _BlockingPromptBridge(_TestBridgeBase):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.active = 0

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder
        self.active += 1
        self.started.set()
        try:
            while not self.release.is_set():
                if cancel_token is not None and cancel_token.is_cancelled:
                    self.cancelled.set()
                    return
                await asyncio.sleep(0)
            yield AgentBridgeEvent(kind="done", text="finished")
        finally:
            if cancel_token is not None and cancel_token.is_cancelled:
                self.cancelled.set()
            self.active -= 1
            self.finished.set()


class _CancellationResistantPromptBridge(_TestBridgeBase):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.release_cleanup = asyncio.Event()
        self.finished = asyncio.Event()

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            while not self.release_cleanup.is_set():
                try:
                    await self.release_cleanup.wait()
                except asyncio.CancelledError:
                    self.cancelled.set()
            raise
        finally:
            self.finished.set()
        if False:
            yield AgentBridgeEvent(kind="done")


class _CancellationIgnoringPromptBridge(_TestBridgeBase):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        self.started.set()
        await self.release.wait()
        yield AgentBridgeEvent(kind="text_delta", text="stale delta")
        yield AgentBridgeEvent(kind="done", text="stale final")


class _CancellationIgnoringToolPromptBridge(_TestBridgeBase):
    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        _ = turn_input, recorder, cancel_token
        yield AgentBridgeEvent(kind="tool_started", tool_name="write", call_id="call-1")
        await self.release.wait()
        yield AgentBridgeEvent(kind="tool_delta", text="working", call_id="call-1")
        yield AgentBridgeEvent(kind="tool_result", result="written", call_id="call-1")
        yield AgentBridgeEvent(kind="text_delta", text="stale delta")
        yield AgentBridgeEvent(kind="done", text="stale final")


async def test_prompt_reclaims_turn_when_vad_races_initial_cancellation():
    bridge = _BlockingPromptBridge()
    bridge.release.set()
    session = make_voice_session(bridge)
    session._is_running = True
    await session.start_turn()
    original_cancel = session.cancel_turn

    async def cancel_then_race_vad(*, barge_in: bool = False) -> None:
        await original_cancel(barge_in=barge_in)
        await session.start_turn()

    session.cancel_turn = cancel_then_race_vad  # type: ignore[method-assign]
    try:
        assert (
            await session.prompt_agent("Classify this call.", role="user", speak=False)
            == "finished"
        )
        assert session._turn_manager.state is TurnManagerState.IDLE
    finally:
        await session.stop(force=True)


async def test_silent_prompt_owns_turn_until_voice_barge_in_drains_it():
    bridge = _BlockingPromptBridge()
    session = make_voice_session(bridge)
    session._is_running = True
    prompt = asyncio.create_task(
        session.prompt_agent("Classify this call.", role="user", speak=False)
    )
    try:
        await asyncio.wait_for(bridge.started.wait(), timeout=1)

        assert session._turn_manager.state is TurnManagerState.PROCESSING
        assert bridge.active == 1

        await session.start_turn()

        assert bridge.finished.is_set()
        assert bridge.cancelled.is_set()
        assert bridge.active == 0
        assert session._turn_manager.state is TurnManagerState.USER_SPEAKING
    finally:
        if not prompt.done():
            prompt.cancel()
        await asyncio.gather(prompt, return_exceptions=True)
        await session.stop(force=True)


async def test_voice_barge_in_does_not_wait_for_resistant_prompt_cleanup():
    bridge = _CancellationResistantPromptBridge()
    transport = FakeTransport()
    session = make_voice_session(bridge, transport=transport, stt=FakeSTT(transcript=""))
    session._is_running = True
    prompt = asyncio.create_task(
        session.prompt_agent("Classify this call.", role="user", speak=False)
    )
    try:
        await asyncio.wait_for(bridge.started.wait(), timeout=1)

        await asyncio.wait_for(session.start_turn(), timeout=0.5)

        assert bridge.cancelled.is_set()
        assert not bridge.finished.is_set()
        assert transport.clear_calls == 1
        assert session._turn_manager.state is TurnManagerState.USER_SPEAKING
    finally:
        bridge.release_cleanup.set()
        await asyncio.gather(prompt, return_exceptions=True)
        await session.stop(force=True)


async def test_cancelled_silent_prompt_suppresses_late_raw_bridge_output():
    bridge = _CancellationIgnoringPromptBridge()
    session = make_voice_session(bridge)
    emitted: list[Event] = []
    session.event_bus.subscribe(AgentDelta, emitted.append)
    session.event_bus.subscribe(AgentFinal, emitted.append)
    prompt = asyncio.create_task(
        session.prompt_agent("Classify this call.", role="user", speak=False)
    )

    try:
        await asyncio.wait_for(bridge.started.wait(), timeout=1)
        assert session._turn is not None
        session._turn.cancel_token.cancel()
        bridge.release.set()

        assert await asyncio.wait_for(prompt, timeout=1) == ""
        assert emitted == []
        assert session._agent_stage._history == []
    finally:
        bridge.release.set()
        await session.stop(force=True)


async def test_silent_prompt_suppresses_output_after_same_turn_republication():
    bridge = _CancellationIgnoringPromptBridge()
    session = make_voice_session(bridge)
    emitted: list[Event] = []
    session.event_bus.subscribe(AgentDelta, emitted.append)
    session.event_bus.subscribe(AgentFinal, emitted.append)
    prompt = asyncio.create_task(
        session.prompt_agent("Classify this call.", role="user", speak=False)
    )

    try:
        await asyncio.wait_for(bridge.started.wait(), timeout=1)
        turn = session._turn
        assert turn is not None
        session._turn = turn
        bridge.release.set()

        assert await asyncio.wait_for(prompt, timeout=1) == ""
        assert emitted == []
        assert session._agent_stage._history == []
    finally:
        bridge.release.set()
        await session.stop(force=True)


async def test_silent_prompt_finalizer_preserves_republished_activity():
    bridge = _CancellationIgnoringPromptBridge()
    session = make_voice_session(bridge)
    prompt = asyncio.create_task(
        session.prompt_agent("Classify this call.", role="user", speak=False)
    )

    try:
        await asyncio.wait_for(bridge.started.wait(), timeout=1)
        turn = session._turn
        assert turn is not None
        manager = session._turn_manager
        manager._transition(TurnManagerState.PROCESSING, reason="test", observe=False)
        bridge.release.set()

        assert await asyncio.wait_for(prompt, timeout=1) == ""
        assert session._turn is turn
        assert session._turn_manager.state is TurnManagerState.PROCESSING
    finally:
        bridge.release.set()
        await session.stop(force=True)


async def test_cancelled_silent_prompt_drains_inflight_tool_without_stale_journal_output():
    bridge = _CancellationIgnoringToolPromptBridge()
    journal = InMemoryRingBuffer(capacity=100)
    session = make_voice_session(bridge, journal=journal)
    tool_started = asyncio.Event()
    lifecycle: list[Event] = []

    def record_event(event: Event) -> None:
        lifecycle.append(event)
        if isinstance(event, ToolCallStarted):
            tool_started.set()

    for event_type in (ToolCallStarted, ToolCallDelta, ToolCallResult, AgentDelta, AgentFinal):
        session.event_bus.subscribe(event_type, record_event)

    prompt = asyncio.create_task(
        session.prompt_agent("Classify this call.", role="user", speak=False)
    )
    try:
        await asyncio.wait_for(tool_started.wait(), timeout=1)
        assert session._turn is not None
        session._turn.cancel_token.cancel()
        bridge.release.set()

        assert await asyncio.wait_for(prompt, timeout=1) == ""
        assert [type(event) for event in lifecycle] == [
            ToolCallStarted,
            ToolCallDelta,
            ToolCallResult,
        ]
        agent_deltas = [record for record in journal.read() if record.name == "agent_delta"]
        assert [record.data["type"] for record in agent_deltas] == [
            "TOOL_STARTED",
            "TOOL_RESULT",
        ]
        complete = next(record for record in journal.read() if record.name == "stage_complete")
        assert complete.data["response"] == ""
    finally:
        bridge.release.set()
        await session.stop(force=True)


async def test_graceful_stop_drains_application_prompt():
    bridge = _BlockingPromptBridge()
    session = make_voice_session(bridge)
    prompt = asyncio.create_task(
        session.prompt_agent("Finish the workflow.", role="user", speak=False)
    )
    await asyncio.wait_for(bridge.started.wait(), timeout=1)

    stopping = asyncio.create_task(session.stop())
    await asyncio.sleep(0.01)

    assert not stopping.done()
    assert not bridge.cancelled.is_set()
    bridge.release.set()

    assert await prompt == "finished"
    await asyncio.wait_for(stopping, timeout=1)
    assert bridge.finished.is_set()


async def test_graceful_stop_rejects_new_application_prompt_during_drain():
    bridge = _BlockingPromptBridge()
    session = make_voice_session(bridge)
    prompt = asyncio.create_task(
        session.prompt_agent("Finish the workflow.", role="user", speak=False)
    )
    await asyncio.wait_for(bridge.started.wait(), timeout=1)

    stopping = asyncio.create_task(session.stop())
    await asyncio.sleep(0)

    with pytest.raises(RuntimeError, match="stopping"):
        await session.prompt_agent("Start another workflow.", role="user", speak=False)

    bridge.release.set()
    assert await prompt == "finished"
    await asyncio.wait_for(stopping, timeout=1)


async def test_prompt_waiting_for_turn_lock_cannot_launch_after_stop():
    bridge = ContextCapturingBridge()
    session = make_voice_session(bridge)
    lock = session._application_turns._agent_turn_lock
    await lock.acquire()
    prompt = asyncio.create_task(session.prompt_agent("late prompt", role="user", speak=False))
    await asyncio.sleep(0)

    await session.stop(force=True)
    lock.release()

    with pytest.raises(RuntimeError, match="stopping"):
        await prompt
    assert bridge.inputs == []


async def test_force_stop_cancels_application_prompt():
    bridge = _BlockingPromptBridge()
    session = make_voice_session(bridge)
    prompt = asyncio.create_task(session.prompt_agent("Do not drain.", role="user", speak=False))
    await asyncio.wait_for(bridge.started.wait(), timeout=1)

    await asyncio.wait_for(session.stop(force=True), timeout=1)

    assert bridge.finished.is_set()
    assert bridge.cancelled.is_set()
    assert bridge.active == 0
    [outcome] = await asyncio.gather(prompt, return_exceptions=True)
    assert isinstance(outcome, asyncio.CancelledError)


async def test_force_stop_escalates_hung_concurrent_graceful_stop():
    bridge = _CancellationResistantPromptBridge()
    session = make_voice_session(bridge)
    prompt = asyncio.create_task(session.prompt_agent("Graceful work.", role="user", speak=False))
    await asyncio.wait_for(bridge.started.wait(), timeout=1)

    graceful = asyncio.create_task(session.stop())
    await asyncio.sleep(0)
    assert not graceful.done()

    try:
        await asyncio.wait_for(session.stop(force=True), timeout=0.5)

        assert session._closed
        assert bridge.cancelled.is_set()
        assert not bridge.finished.is_set()
    finally:
        bridge.release_cleanup.set()
        await asyncio.gather(prompt, graceful, return_exceptions=True)


async def test_graceful_stop_cancels_prompt_after_bounded_wait_before_teardown(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("easycat.session._lifecycle.SESSION_GRACEFUL_PROMPT_TIMEOUT_S", 0.05)
    bridge = _CancellationResistantPromptBridge()
    session = make_voice_session(bridge)
    transport = session.transport
    prompt_cancelled_before_disconnect: list[bool] = []
    original_disconnect = transport.disconnect

    async def recording_disconnect() -> None:
        prompt_cancelled_before_disconnect.append(bridge.cancelled.is_set())
        await original_disconnect()

    monkeypatch.setattr(transport, "disconnect", recording_disconnect)
    prompt = asyncio.create_task(session.prompt_agent("Slow work.", role="user", speak=False))
    await asyncio.wait_for(bridge.started.wait(), timeout=1)

    try:
        await asyncio.wait_for(session.stop(), timeout=1)

        assert session._closed
        assert bridge.cancelled.is_set()
        # Cancellation-resistant cleanup is still parked with its caller, but
        # cancellation was requested before the transport went away.
        assert not bridge.finished.is_set()
        assert prompt_cancelled_before_disconnect == [True]
    finally:
        bridge.release_cleanup.set()
        await asyncio.gather(prompt, return_exceptions=True)


async def test_reset_state_bounded_drains_active_application_prompt():
    bridge = _CancellationResistantPromptBridge()
    session = make_voice_session(bridge)
    prompt = asyncio.create_task(session.prompt_agent("Temporary work.", role="user", speak=False))
    await asyncio.wait_for(bridge.started.wait(), timeout=1)

    try:
        await asyncio.wait_for(session.reset_state(), timeout=0.5)

        assert bridge.cancelled.is_set()
        assert not bridge.finished.is_set()
        assert session._turn_manager.state is TurnManagerState.IDLE
        assert session._agent_stage._history == []
    finally:
        bridge.release_cleanup.set()
        await asyncio.gather(prompt, return_exceptions=True)
        await session.stop(force=True)
    assert session._agent_stage._history == []


@pytest.mark.parametrize("speak", [False, True])
async def test_application_prompt_emits_balanced_turn_lifecycle(speak: bool):
    session = make_voice_session(ContextCapturingBridge())
    lifecycle: list[type[Event]] = []
    session.event_bus.subscribe(TurnStarted, lambda event: lifecycle.append(type(event)))
    session.event_bus.subscribe(TurnEnded, lambda event: lifecycle.append(type(event)))
    if speak:
        await session.start()

    await session.prompt_agent("Run workflow.", role="user", speak=speak)

    assert lifecycle == [TurnStarted, TurnEnded]
    await session.stop(force=True)


async def test_prompt_agent_can_run_silently_before_audio_start():
    bridge = ContextCapturingBridge(response_prefix="silent")
    tts = FakeTTS()
    session = make_voice_session(bridge, tts=tts)

    response = await session.prompt_agent(
        "Classify this call.",
        role="user",
        speak=False,
    )

    assert response == "silent:Classify this call."
    assert bridge.contexts == [[]]
    assert tts.synthesized_texts == []


async def test_prompt_agent_validates_surface_and_lifecycle():
    session = make_voice_session(ContextCapturingBridge())

    with pytest.raises(ValueError, match="non-empty"):
        await session.prompt_agent(" ", speak=False)
    with pytest.raises(ValueError, match="role"):
        await session.prompt_agent("hello", role="assistant", speak=False)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="started"):
        await session.prompt_agent("hello")
