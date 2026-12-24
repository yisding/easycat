"""Chapter 14's agent decides what a debug bundle may contain about it."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from easycat.integrations.agents import GenericWorkflowBridge
from easycat.integrations.agents.base import NULL_RECORDER
from easycat.session.actions import EndCallAction, SessionActions

ROOT = Path(__file__).resolve().parents[2]
MAIN = ROOT / "docs" / "teaching" / "14-bring-your-own-agent" / "main.py"


@pytest.mark.asyncio
async def test_goodbye_turn_queues_a_hang_up_and_snapshots_no_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = importlib.util.spec_from_file_location("teaching_ch14_snapshot", MAIN)
    assert spec is not None and spec.loader is not None
    chapter = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, chapter)
    spec.loader.exec_module(chapter)

    actions = SessionActions()
    workflow = chapter.MyWorkflow(SimpleNamespace(), actions)
    bridge = GenericWorkflowBridge(workflow)
    reply = [
        chunk
        async for chunk in workflow.on_user_turn(
            "goodbye", recorder=NULL_RECORDER, cancel_token=None
        )
    ]
    expected_state = {
        "message_count": 3,
        "history_roles": ["system", "user", "assistant"],
        "last_assistant_chars": 31,
        "session_action_pending": True,
    }

    assert "".join(reply) == "Sure, ending the call. Goodbye."
    assert bridge.snapshot_state().fields == {
        "display_name": "MyWorkflow",
        "mode": "deep",
        "workflow_state": expected_state,
    }
    assert json.loads(bridge._serialize_framework_state()) == expected_state
    queued = actions.drain()
    assert len(queued) == 1
    assert isinstance(queued[0], EndCallAction)
    assert queued[0].reason == "user requested hang-up"
    assert queued[0].no_interrupt is True
