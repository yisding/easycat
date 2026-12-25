"""The bot finds its way through the menu of a phone system."""

from __future__ import annotations

import asyncio
import math
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from easycat.events import EventBus, STTFinal
from easycat.telephony.ivr import (
    DTMFDelivery,
    IVRAction,
    IVRActionType,
    IVRNavigator,
    IVRNavigatorConfig,
)


class TestIVRNavigatorConfig:
    @pytest.mark.parametrize("max_depth", [0, -1])
    def test_rejects_non_positive_max_depth(self, max_depth: int) -> None:
        with pytest.raises(ValueError, match="max_depth"):
            IVRNavigatorConfig(max_depth=max_depth)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("prompt_timeout_s", 0.0),
            ("agent_timeout_s", 0.0),
            *[
                (field, value)
                for field in ("prompt_timeout_s", "agent_timeout_s", "agent_retry_delay_s")
                # The last one is too large for a float.
                for value in (-0.1, math.nan, math.inf, 10**400)
            ],
        ],
    )
    def test_rejects_an_impossible_time(self, field: str, value: float) -> None:
        with pytest.raises(ValueError, match=field):
            IVRNavigatorConfig(**{field: value})


class TestIVRNavigator:
    def test_start_stop_lifecycle(self) -> None:
        bus = EventBus()
        nav = IVRNavigator(bus)
        nav.start()
        assert nav._started is True
        nav.stop()
        assert nav._started is False

    async def test_receives_stt_final_during_ivr_state(self) -> None:
        bus = EventBus()
        received_prompts: list[str] = []

        async def mock_agent(ctx: dict) -> dict:
            received_prompts.append(ctx["prompt"])
            return {"action": "wait"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="press 1 for sales"))
            assert received_prompts == ["press 1 for sales"]
        finally:
            nav.stop()

    async def test_ignores_stt_when_not_active(self) -> None:
        bus = EventBus()
        received_prompts: list[str] = []

        async def mock_agent(ctx: dict) -> dict:
            received_prompts.append(ctx["prompt"])
            return {"action": "wait"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        # Not activated
        try:
            await bus.emit(STTFinal(text="press 1 for sales"))
            assert received_prompts == []
        finally:
            nav.stop()

    def test_activate_deactivate(self) -> None:
        bus = EventBus()
        nav = IVRNavigator(bus)
        inactive = nav._activation_epoch.capture()
        assert nav._active is False
        nav.activate()
        active = nav._activation_epoch.capture()
        assert nav._active is True
        assert not inactive.is_current()
        nav.activate()
        assert active.is_current()
        nav.deactivate()
        assert nav._active is False
        assert not active.is_current()


class TestIVRAgentDecision:
    async def test_deactivate_discards_blocked_agent_decision(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        callback_started = asyncio.Event()
        release_callback = asyncio.Event()
        delivery = MagicMock(spec=DTMFDelivery)
        delivery.send_dtmf_with_retry = AsyncMock(return_value=True)

        async def blocked_agent(ctx: dict) -> dict:
            callback_started.set()
            await release_callback.wait()
            return {"action": "dtmf", "digits": "9"}

        nav = IVRNavigator(bus, agent_callback=blocked_agent, dtmf_delivery=delivery)
        nav.start()
        nav.activate()
        emit_task = asyncio.create_task(bus.emit(STTFinal(text="Press 9 for support")))
        try:
            await asyncio.wait_for(callback_started.wait(), timeout=1.0)
            nav.deactivate()
            release_callback.set()
            await asyncio.wait_for(emit_task, timeout=1.0)

            assert actions == []
            assert nav.menu_depth == 0
            assert nav.history == []
            assert nav._timer_tasks.empty
            delivery.send_dtmf_with_retry.assert_not_awaited()
        finally:
            release_callback.set()
            if not emit_task.done():
                await emit_task
            nav.stop()

    async def test_reactivate_does_not_adopt_blocked_prior_activation_decision(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        callback_started = asyncio.Event()
        release_callback = asyncio.Event()
        delivery = MagicMock(spec=DTMFDelivery)
        delivery.send_dtmf_with_retry = AsyncMock(return_value=True)

        async def blocked_agent(ctx: dict) -> dict:
            callback_started.set()
            await release_callback.wait()
            return {"action": "dtmf", "digits": "9"}

        nav = IVRNavigator(bus, agent_callback=blocked_agent, dtmf_delivery=delivery)
        nav.start()
        nav.activate()
        emit_task = asyncio.create_task(bus.emit(STTFinal(text="Press 9 for support")))
        try:
            await asyncio.wait_for(callback_started.wait(), timeout=1.0)
            nav.deactivate()
            nav.activate()
            release_callback.set()
            await asyncio.wait_for(emit_task, timeout=1.0)

            assert nav._active is True
            assert actions == []
            assert nav.menu_depth == 0
            assert nav.history == []
            assert nav._timer_tasks.empty
            delivery.send_dtmf_with_retry.assert_not_awaited()
        finally:
            release_callback.set()
            if not emit_task.done():
                await emit_task
            nav.stop()

    async def test_agent_returns_dtmf_action(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            assert len(actions) == 1
            assert actions[0].type == IVRActionType.DTMF
            assert actions[0].digits == "1"
        finally:
            nav.stop()

    async def test_agent_returns_speak_action(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "speak", "text": "billing"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Say billing or sales"))
            assert len(actions) == 1
            assert actions[0].type == IVRActionType.SPEAK
            assert actions[0].text == "billing"
        finally:
            nav.stop()

    async def test_agent_returns_wait_action(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "wait"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Please hold"))
            # "wait" doesn't emit an action immediately.
            assert len(actions) == 0
        finally:
            nav.stop()

    async def test_agent_returns_hangup_action(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "hangup"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="invalid menu"))
            assert len(actions) == 1
            assert actions[0].type == IVRActionType.HANGUP
        finally:
            nav.stop()

    async def test_malformed_agent_result_waits_without_advancing(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> Any:
            return None

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            assert actions == []
            assert nav.menu_depth == 0
            assert not nav._timer_tasks.empty
        finally:
            nav.stop()

    async def test_returned_exception_is_a_malformed_result_not_a_crash(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        call_count = 0

        async def mock_agent(ctx: dict) -> Any:
            nonlocal call_count
            call_count += 1
            return ValueError("returned rather than raised")

        nav = IVRNavigator(
            bus,
            agent_callback=mock_agent,
            config=IVRNavigatorConfig(agent_retry_delay_s=0.0),
        )
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            assert call_count == 1
            assert actions == []
            assert nav.menu_depth == 0
            assert not nav._timer_tasks.empty
        finally:
            nav.stop()

    async def test_agent_timeout_retries_prompt(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        call_count = 0
        never_released = asyncio.Event()

        async def slow_then_fast_agent(ctx: dict) -> dict:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await never_released.wait()
            return {"action": "dtmf", "digits": "1"}

        cfg = IVRNavigatorConfig(agent_timeout_s=0.05, agent_retry_delay_s=0.0)
        nav = IVRNavigator(bus, agent_callback=slow_then_fast_agent, config=cfg)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            # First call times out, retry succeeds.
            assert call_count == 2
            dtmf_actions = [a for a in actions if a.type == IVRActionType.DTMF]
            assert len(dtmf_actions) == 1
        finally:
            nav.stop()

    async def test_agent_persistent_crash_escalates_to_hangup(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        call_count = 0

        async def crashing_agent(ctx: dict) -> dict:
            nonlocal call_count
            call_count += 1
            raise TypeError("malformed callback")

        cfg = IVRNavigatorConfig(agent_retry_delay_s=0.0)
        nav = IVRNavigator(bus, agent_callback=crashing_agent, config=cfg)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            # First crash retries once; the retry crashes too → escalate.
            assert call_count == 2
            hangups = [a for a in actions if a.type == IVRActionType.HANGUP]
            assert len(hangups) == 1
            assert nav._active is False
        finally:
            nav.stop()

    async def test_agent_crash_then_recover(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        call_count = 0

        async def flaky_agent(ctx: dict) -> dict:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise KeyError("transient")
            return {"action": "dtmf", "digits": "1"}

        cfg = IVRNavigatorConfig(agent_retry_delay_s=0.0)
        nav = IVRNavigator(bus, agent_callback=flaky_agent, config=cfg)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            # First attempt crashes, retry succeeds → DTMF, no hangup.
            assert call_count == 2
            dtmf_actions = [a for a in actions if a.type == IVRActionType.DTMF]
            assert len(dtmf_actions) == 1
            hangups = [a for a in actions if a.type == IVRActionType.HANGUP]
            assert len(hangups) == 0
        finally:
            nav.stop()

    async def test_agent_crash_then_timeout_is_transient(self) -> None:
        """Only the second attempt decides whether to wait or to hang up."""
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)
        call_count = 0

        async def crash_then_slow_agent(ctx: dict) -> dict:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise KeyError("transient crash")
            await asyncio.sleep(1.0)  # exceed agent_timeout_s on the retry
            return {"action": "dtmf", "digits": "1"}

        cfg = IVRNavigatorConfig(agent_timeout_s=0.05, agent_retry_delay_s=0.0)
        nav = IVRNavigator(bus, agent_callback=crash_then_slow_agent, config=cfg)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            # First crash, retry times out → transient: re-arm, no hangup.
            assert call_count == 2
            hangups = [a for a in actions if a.type == IVRActionType.HANGUP]
            assert len(hangups) == 0
            assert nav._active is True
            assert not nav._timer_tasks.empty
        finally:
            nav.stop()

    async def test_agent_receives_full_context(self) -> None:
        bus = EventBus()
        captured_contexts: list[dict] = []

        async def mock_agent(ctx: dict) -> dict:
            captured_contexts.append(ctx)
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            ctx = captured_contexts[0]
            assert "prompt" in ctx
            assert "menu_depth" in ctx
            assert "history" in ctx
            assert ctx["prompt"] == "Press 1 for sales"
            assert ctx["menu_depth"] == 0
        finally:
            nav.stop()


class TestIVRNavigation:
    async def test_single_level_navigation(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            assert len(actions) == 1
            assert actions[0].digits == "1"
        finally:
            nav.stop()

    async def test_multi_level_navigation(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        call_count = 0

        async def mock_agent(ctx: dict) -> dict:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return {"action": "dtmf", "digits": "1"}
            return {"action": "dtmf", "digits": "3"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            await bus.emit(STTFinal(text="Press 3 for returns"))
            assert len(actions) == 2
            assert actions[0].digits == "1"
            assert actions[1].digits == "3"
        finally:
            nav.stop()

    async def test_menu_depth_tracked(self) -> None:
        bus = EventBus()

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1"))
            await bus.emit(STTFinal(text="Press 2"))
            assert nav.menu_depth == 2
        finally:
            nav.stop()

    async def test_navigation_history_stored(self) -> None:
        bus = EventBus()

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        nav = IVRNavigator(bus, agent_callback=mock_agent)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            history = nav.history
            assert len(history) == 1
            assert history[0][0] == "Press 1 for sales"
            assert history[0][1]["action"] == "dtmf"
        finally:
            nav.stop()

    async def test_max_depth_exceeded(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "dtmf", "digits": "1"}

        cfg = IVRNavigatorConfig(max_depth=2)
        nav = IVRNavigator(bus, agent_callback=mock_agent, config=cfg)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Level 1"))
            await bus.emit(STTFinal(text="Level 2"))
            await bus.emit(STTFinal(text="Level 3"))
            # Third navigation exceeds max_depth=2 → hangup emitted
            hangups = [a for a in actions if a.type == IVRActionType.HANGUP]
            assert len(hangups) >= 1
        finally:
            nav.stop()

    async def test_ivr_timeout_reprompt(self) -> None:
        bus = EventBus()
        actions: list[IVRAction] = []
        bus.subscribe(IVRAction, actions.append)

        async def mock_agent(ctx: dict) -> dict:
            return {"action": "wait"}

        cfg = IVRNavigatorConfig(prompt_timeout_s=0.05)
        nav = IVRNavigator(bus, agent_callback=mock_agent, config=cfg)
        nav.start()
        nav.activate()
        try:
            await bus.emit(STTFinal(text="Press 1 for sales"))
            await asyncio.sleep(0.3)
            # Timeout should emit a WAIT action.
            waits = [a for a in actions if a.type == IVRActionType.WAIT]
            assert len(waits) >= 1
        finally:
            nav.stop()

    async def test_stop_cancels_owned_prompt_timer(self) -> None:
        bus = EventBus()

        async def mock_agent(_ctx: dict) -> dict:
            return {"action": "wait"}

        nav = IVRNavigator(
            bus,
            agent_callback=mock_agent,
            config=IVRNavigatorConfig(prompt_timeout_s=5.0),
        )
        nav.start()
        nav.activate()
        await bus.emit(STTFinal(text="Press 1 for sales"))

        (timer,) = nav._timer_tasks.tasks()

        nav.stop()
        await asyncio.sleep(0)

        assert timer.cancelled()
        assert nav._timer_tasks.empty


# ── DTMF delivery ────────────────────────────────────────────────


# ── Spelled-out menu keys ─────────────────────────────────────────
