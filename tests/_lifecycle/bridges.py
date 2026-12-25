"""Lifecycle scenario suite for EasyCat's built-in agent bridges.

The public :class:`easycat.testing.AgentBridgeContractSuite` checks only what
any third-party bridge can expose through its factory. This suite is stronger:
SDK-specific drivers cause controlled faults, then report what they saw as the
normalized observations asserted here.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Literal, Protocol

import pytest

from easycat.agents.base import AgentBridgeEvent, FrameworkStateSnapshot
from easycat.agents.text_stream import AgentTextStream
from tests._lifecycle.scenario_suite import ScenarioSuite

BridgeLifecycleScenario = Literal[
    "interruption_prior_turn_isolation",
    "recorder_transient_cleanup",
    "stream_close_cleanup",
    "tool_inflight_cancellation_drain",
    "unknown_event_tolerance",
]
ALL_BRIDGE_LIFECYCLE_SCENARIOS: frozenset[BridgeLifecycleScenario] = frozenset(
    {
        "interruption_prior_turn_isolation",
        "recorder_transient_cleanup",
        "stream_close_cleanup",
        "tool_inflight_cancellation_drain",
        "unknown_event_tolerance",
    }
)


class ControlledEvents:
    """The event stream of a framework: it waits at each ``asyncio.Event`` among the items."""

    def __init__(self, items: list[object]) -> None:
        self._items = items
        self._index = 0
        self.started = False
        self.exhausted = False
        self.closed = False
        self.waiting = asyncio.Event()
        self.close_calls = 0
        self.running_work_cancelled = False

    def __aiter__(self) -> ControlledEvents:
        return self

    async def __anext__(self) -> Any:
        self.started = True
        while not self.closed and self._index < len(self._items):
            item = self._items[self._index]
            self._index += 1
            if isinstance(item, asyncio.Event):
                self.waiting.set()
                await item.wait()
                continue
            return item
        if not self.closed:
            self.exhausted = True
        raise StopAsyncIteration

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.close_calls += 1
        self.running_work_cancelled = not self.exhausted


@dataclass(frozen=True)
class NormalizedHistoryEntry:
    """Framework-neutral history entry exposed by a lifecycle driver."""

    role: str
    text: str


@dataclass(frozen=True)
class NormalizedLifecycleState:
    """State that every driver must be able to inspect without SDK internals."""

    history: tuple[NormalizedHistoryEntry, ...] = ()
    active_streams: int = 0
    transient_items: int = 0


@dataclass(frozen=True)
class UnknownEventObservation:
    """Events visible after the driver injects malformed and unknown input."""

    events: tuple[AgentBridgeEvent, ...]


@dataclass(frozen=True)
class ToolCancellationObservation:
    """Normalized tool-drain and delivered-text state around cancellation."""

    events_before_cancel: tuple[AgentBridgeEvent, ...]
    events_after_cancel: tuple[AgentBridgeEvent, ...]
    tool_phases_before_cancel: tuple[str, ...]
    tool_phases_after_cancel: tuple[str, ...]
    committed_assistant_text: str
    inner_stream_close_calls: int


@dataclass(frozen=True)
class StreamCloseObservation:
    """Innermost-stream effects after the consumer closes the bridge stream."""

    inner_stream_close_calls: int
    running_work_cancelled: bool


@dataclass(frozen=True)
class RecorderCleanupObservation:
    """Recorder and bridge-transient state after closing a live stream."""

    entered_cursor_ids: tuple[str, ...]
    exited_cursor_ids: tuple[str, ...]
    transient_items_after_close: int
    inner_stream_close_calls: int


@dataclass(frozen=True)
class HistoryIsolationObservation:
    """History projection before and after an empty current turn is interrupted."""

    prior_history_before: tuple[NormalizedHistoryEntry, ...]
    prior_history_after: tuple[NormalizedHistoryEntry, ...]


class BridgeLifecycleScenarioDriver(Protocol):
    """Capability driver consumed by :class:`BridgeLifecycleScenarioSuite`.

    A built-in SDK driver owns injection details.  It must return direct
    observations (events, cursor ids, close counts, and normalized history),
    leaving the pass/fail policy in the shared suite.
    """

    async def observe_unknown_event_tolerance(
        self, *, valid_text: str
    ) -> UnknownEventObservation: ...

    async def observe_tool_inflight_cancellation(
        self, *, delivered_text: str
    ) -> ToolCancellationObservation: ...

    async def observe_stream_close_cleanup(self) -> StreamCloseObservation: ...

    async def observe_recorder_transient_cleanup(self) -> RecorderCleanupObservation: ...

    async def observe_interruption_history_isolation(
        self, *, prior_user_text: str, prior_assistant_text: str
    ) -> HistoryIsolationObservation: ...

    def normalized_state(self) -> NormalizedLifecycleState: ...

    def snapshot_state(self) -> FrameworkStateSnapshot: ...

    def reset(self) -> None: ...


class BridgeLifecycleScenarioSuite(ScenarioSuite):
    """Shared lifecycle assertions for first-party bridge capability drivers."""

    pytestmark: ClassVar[list[Any]] = [pytest.mark.contract]

    scenario_matrix = "bridge lifecycle"
    driver_factory: ClassVar[Callable[[], BridgeLifecycleScenarioDriver] | None] = None
    applicable_scenarios: ClassVar[frozenset[BridgeLifecycleScenario]] = (
        ALL_BRIDGE_LIFECYCLE_SCENARIOS
    )
    valid_text: ClassVar[str] = "valid response after unknown input"
    delivered_text: ClassVar[str] = "delivered partial"
    prior_user_text: ClassVar[str] = "prior question"
    prior_assistant_text: ClassVar[str] = "prior answer"

    @pytest.fixture
    def driver(self) -> BridgeLifecycleScenarioDriver:
        return self.build_driver()

    async def test_unknown_event_tolerance(self, driver: BridgeLifecycleScenarioDriver) -> None:
        self._require_scenario("unknown_event_tolerance")
        observation = await self._observe(
            driver.observe_unknown_event_tolerance(valid_text=self.valid_text),
            scenario="unknown_event_tolerance",
        )

        assert [event.kind for event in observation.events] == ["text_delta", "done"]
        assert observation.events[0].text == self.valid_text
        assert observation.events[-1].text == self.valid_text
        self._assert_postconditions(driver)

    async def test_tool_inflight_cancellation_drain(
        self, driver: BridgeLifecycleScenarioDriver
    ) -> None:
        self._require_scenario("tool_inflight_cancellation_drain")
        observation = await self._observe(
            driver.observe_tool_inflight_cancellation(delivered_text=self.delivered_text),
            scenario="tool_inflight_cancellation_drain",
        )

        before_text = AgentTextStream()
        for event in observation.events_before_cancel:
            before_text.apply(event)
        assert before_text.text == self.delivered_text
        assert all(event.kind != "done" for event in observation.events_before_cancel)
        assert all(
            event.kind not in {"text_delta", "text_replace"}
            for event in observation.events_after_cancel
        )
        assert observation.tool_phases_before_cancel
        assert observation.tool_phases_before_cancel[0] == "start"
        assert "result" not in observation.tool_phases_before_cancel
        assert observation.tool_phases_after_cancel
        assert observation.tool_phases_after_cancel[-1] == "result"
        assert all(phase in {"delta", "result"} for phase in observation.tool_phases_after_cancel)
        assert observation.committed_assistant_text == self.delivered_text
        assert observation.inner_stream_close_calls == 1
        self._assert_postconditions(driver)

    async def test_stream_close_cleanup(self, driver: BridgeLifecycleScenarioDriver) -> None:
        self._require_scenario("stream_close_cleanup")
        observation = await self._observe(
            driver.observe_stream_close_cleanup(),
            scenario="stream_close_cleanup",
        )

        assert observation.inner_stream_close_calls == 1
        assert observation.running_work_cancelled is True
        self._assert_postconditions(driver)

    async def test_recorder_transient_cleanup(self, driver: BridgeLifecycleScenarioDriver) -> None:
        self._require_scenario("recorder_transient_cleanup")
        observation = await self._observe(
            driver.observe_recorder_transient_cleanup(),
            scenario="recorder_transient_cleanup",
        )

        assert Counter(observation.entered_cursor_ids) == Counter(observation.exited_cursor_ids)
        assert observation.entered_cursor_ids
        assert observation.transient_items_after_close == 0
        assert observation.inner_stream_close_calls == 1
        self._assert_postconditions(driver)

    async def test_interruption_prior_turn_isolation(
        self, driver: BridgeLifecycleScenarioDriver
    ) -> None:
        self._require_scenario("interruption_prior_turn_isolation")
        observation = await self._observe(
            driver.observe_interruption_history_isolation(
                prior_user_text=self.prior_user_text,
                prior_assistant_text=self.prior_assistant_text,
            ),
            scenario="interruption_prior_turn_isolation",
        )
        expected = (
            NormalizedHistoryEntry(role="user", text=self.prior_user_text),
            NormalizedHistoryEntry(role="assistant", text=self.prior_assistant_text),
        )

        assert observation.prior_history_before == expected
        assert observation.prior_history_after == expected
        self._assert_postconditions(driver)

    @staticmethod
    def _assert_postconditions(driver: BridgeLifecycleScenarioDriver) -> None:
        before_reset = driver.snapshot_state()
        assert isinstance(before_reset, FrameworkStateSnapshot)
        json.dumps(before_reset.fields)

        driver.reset()
        after_reset = driver.snapshot_state()
        assert isinstance(after_reset, FrameworkStateSnapshot)
        json.dumps(after_reset.fields)
        assert driver.normalized_state() == NormalizedLifecycleState()
