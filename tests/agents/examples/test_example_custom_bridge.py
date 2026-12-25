"""Example 5: Custom AgentBridge from scratch.

Mirrors plan appendix Example 5 — a minimal bridge that wraps a raw
inference backend (mocked here) and emits ``AgentBridgeEvent`` yields
with full recorder calls.

This fixture runs end-to-end without any third-party SDK.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator

from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    ExecutionCursor,
    FrameworkStateSnapshot,
    UnitKind,
)
from easycat.cancel import CancelToken
from easycat.journal.records import ErrorInfo

# ── Custom bridge (matches plan appendix Example 5) ─────────────


class DirectChatBridge:
    """Minimal custom bridge: mocked chat completions with no framework."""

    def __init__(self, *, model: str, system: str) -> None:
        self._model = model
        self._system = system
        self._history: list[dict[str, str]] = []

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        cursor = ExecutionCursor(
            unit_id=f"turn-{turn_input.turn_id or 'x'}",
            unit_kind=UnitKind.AGENT,
            display_name="DirectChat",
            parent_unit_id=None,
            entered_at=time.monotonic_ns(),
            committable=False,
        )
        recorder.record_unit_entered(cursor)

        self._history.append({"role": "user", "content": turn_input.text})

        # Simulate streaming response.
        response_text = f"You said: {turn_input.text}"
        try:
            for word in response_text.split():
                if cancel_token and cancel_token.is_cancelled:
                    break
                yield AgentBridgeEvent(kind="text_delta", text=word + " ")

            self._history.append({"role": "assistant", "content": response_text})
            recorder.record_unit_exited(cursor.with_committable(True), reason="stream_complete")
            yield AgentBridgeEvent(kind="done", text=response_text)
        except Exception as exc:
            recorder.record_framework_error(ErrorInfo.from_exception(exc))
            recorder.record_unit_exited(cursor, reason="error")
            raise

    def snapshot_state(self) -> FrameworkStateSnapshot:
        return FrameworkStateSnapshot(
            fields={
                "model": self._model,
                "turn_count": len(self._history) // 2,
            },
            kind="custom_chat",
        )

    def apply_interruption(
        self,
        delivered_text: str,
        *,
        note: str | None = None,
        recorder=None,
    ) -> None:
        if note is not None:
            self._history.append({"role": "system", "content": note})
        elif self._history and self._history[-1]["role"] == "assistant":
            if delivered_text:
                self._history[-1]["content"] = delivered_text + "..."
            else:
                self._history.pop()

    def replace_last_assistant_text(self, text: str) -> None:
        for entry in reversed(self._history):
            if entry["role"] == "assistant":
                entry["content"] = text
                break

    def reset(self) -> None:
        self._history.clear()


# ── Tests ────────────────────────────────────────────────────────


class TestCustomBridgeExample:
    """Plan appendix Example 5 — custom AgentBridge."""

    def test_implements_agent_bridge(self):
        """Custom bridge must implement AgentBridge directly."""
        from easycat.agents.base import AgentBridge

        bridge = DirectChatBridge(model="test", system="test")
        assert isinstance(bridge, AgentBridge)
