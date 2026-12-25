"""Shared fixtures for agent bridge integration tests."""

from __future__ import annotations

import importlib.util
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


@pytest.fixture
def langchain_messages(monkeypatch):
    """Stand in for the message classes when langchain-core is not installed."""
    if importlib.util.find_spec("langchain_core") is not None:
        return
    messages = types.ModuleType("langchain_core.messages")
    for name, message_type in (
        ("AIMessage", "ai"),
        ("HumanMessage", "human"),
        ("SystemMessage", "system"),
        ("ToolMessage", "tool"),
    ):
        setattr(messages, name, type(name, (types.SimpleNamespace,), {"type": message_type}))
    monkeypatch.setitem(sys.modules, "langchain_core", types.ModuleType("langchain_core"))
    monkeypatch.setitem(sys.modules, "langchain_core.messages", messages)
