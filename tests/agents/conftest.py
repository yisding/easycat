"""Shared fixtures for agent bridge integration tests."""

from __future__ import annotations

import sys
import types

import pytest

from ._llama_agents_bridge_support import (
    HumanResponseEvent,
    InputRequiredEvent,
    StartEvent,
    StopEvent,
    _FakeWorkflowBase,
)


@pytest.fixture
def fake_workflows_modules(monkeypatch):
    workflows = types.ModuleType("workflows")
    workflows.Workflow = _FakeWorkflowBase
    workflows.StartEvent = StartEvent
    workflows.StopEvent = StopEvent
    workflows.InputRequiredEvent = InputRequiredEvent
    workflows.HumanResponseEvent = HumanResponseEvent
    events = types.ModuleType("workflows.events")
    events.StartEvent = StartEvent
    events.StopEvent = StopEvent
    events.InputRequiredEvent = InputRequiredEvent
    events.HumanResponseEvent = HumanResponseEvent
    monkeypatch.setitem(sys.modules, "workflows", workflows)
    monkeypatch.setitem(sys.modules, "workflows.events", events)
