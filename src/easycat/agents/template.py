"""The base class for a new agent bridge. The guide is docs/extending/agent-bridge.md."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, ClassVar
from uuid import uuid4

from easycat._internal.concurrency import aclose_quietly
from easycat.agents._interruption import journal_interruption
from easycat.agents._state_serialization import serialize_framework_state
from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    ExecutionCursor,
    FrameworkStateSnapshot,
    UnitKind,
)
from easycat.agents.text_stream import AgentTextStream
from easycat.cancel import CancelToken


class BridgeTemplate:
    """A bridge without the part that translates the framework.

    A subclass writes :meth:`stream_events`, :meth:`truncate_reply` and
    :meth:`snapshot_state`. It inherits the unit of each turn in the journal, the
    records around an interruption, the serialized state without secrets, and history
    methods that do nothing.

    To receive the ``mcp_servers`` of a session, add ``configure_runtime``. Its contract
    is in ``docs/teaching/14-bring-your-own-agent/README.md``.
    """

    #: ``unit_kind`` stamped on the per-turn cursor; override per framework.
    TURN_UNIT_KIND: ClassVar[UnitKind | str] = UnitKind.WORKFLOW_NODE

    #: Prefix for generated per-turn cursor ids (``<prefix>-<hex8>``).
    TURN_UNIT_ID_PREFIX: ClassVar[str] = "turn"

    #: What the journal calls this bridge's interruption change.
    interruption_kind: str = "interrupt_truncate"

    def __init__(self, *, display_name: str | None = None) -> None:
        self._display_name = display_name or type(self).__name__
        #: Last structured output of a turn; subclasses set this during
        #: :meth:`stream_events` and the inherited ``done`` event carries it.
        self._last_output: Any = None

    # ── Author surface (subclasses must implement) ────────────────

    def stream_events(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        """Translate one framework turn into bridge events.

        Implement as an ``async def`` generator (or return an async
        iterator).  Yield ``text_delta`` / ``tool_*`` events as they
        occur; do **not** yield the final ``done`` event — the template
        emits it with the accumulated text and ``self._last_output``.
        """
        raise NotImplementedError(f"{type(self).__name__} must implement stream_events()")

    def snapshot_state(self) -> FrameworkStateSnapshot:
        """Return a JSON-safe snapshot of the current framework state."""
        raise NotImplementedError(f"{type(self).__name__} must implement snapshot_state()")

    def truncate_reply(self, delivered_text: str) -> None:
        """Cut the last assistant message down to ``delivered_text``.

        ``delivered_text`` is what the user heard of the interrupted reply, or
        ``""`` when they heard nothing.  Change only the current turn: stop at
        the latest user message, because an interruption can come before this
        turn has an assistant message.
        """
        raise NotImplementedError(f"{type(self).__name__} must implement truncate_reply()")

    # ── Optional hooks ────────────────────────────────────────────

    def on_turn_start(self, turn_input: AgentTurnInput, recorder: AgentRecorder) -> None:
        """Per-turn setup hook, called after the turn cursor is entered."""

    def _serialize_framework_state(self) -> bytes:
        """Serialize framework state for artifact storage, scrubbed.

        Default: JSON-encode :meth:`snapshot_state` fields after
        recursively redacting secret-looking nested keys and sensitive
        string values. Top-level keys that look like credentials are
        still dropped entirely. Artifacts end up in debug bundles that
        can be shared, so secrets must never be dumped. Override when
        richer (still scrubbed!) state is available.
        """
        try:
            fields = self.snapshot_state().fields
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return b"{}"
        return serialize_framework_state(fields)

    # ── Inherited boilerplate: invoke lifecycle ───────────────────

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        cursor = ExecutionCursor(
            unit_id=f"{self.TURN_UNIT_ID_PREFIX}-{uuid4().hex[:8]}",
            unit_kind=self.TURN_UNIT_KIND,
            display_name=self._display_name,
            committable=False,
        )
        accumulated = AgentTextStream()
        # The unit is also closed when the runner cancels the turn. The recorder would
        # refuse the next one otherwise.
        with recorder.turn_cursor(cursor):
            self._last_output = None
            self.on_turn_start(turn_input, recorder)
            stream = self.stream_events(turn_input, recorder, cancel_token)
            try:
                async for ev in stream:
                    accumulated.apply(ev)
                    yield ev
            finally:
                # A barge-in closes this generator, not the author's. Close that one now, so
                # that its cleanup has run before ``apply_interruption()``.
                await aclose_quietly(stream)

        yield AgentBridgeEvent(
            kind="done",
            text=accumulated.text,
            structured_output=self._last_output,
        )

    # ── Inherited boilerplate: interruption ───────────────────────

    def apply_interruption(
        self,
        delivered_text: str,
        *,
        note: str | None = None,
        recorder: AgentRecorder | None = None,
    ) -> None:
        """Append ``note``, or journal and run :meth:`truncate_reply`."""
        if note is not None:
            self.append_note(note)
            return
        journal_interruption(
            recorder,
            kind=self.interruption_kind,
            state_ref=f"{self.TURN_UNIT_ID_PREFIX}-{id(self):x}",
            serialize_state=self._serialize_framework_state,
            change=lambda: self.truncate_reply(delivered_text),
        )

    # ── Inherited boilerplate: safe no-op history methods ─────────

    def append_note(self, note: str) -> None:
        """Add an interruption note to the history, for ``interruption_mode="message"``.

        No-op by default; override if the bridge keeps its own history.
        """

    def replace_last_assistant_text(self, text: str) -> None:
        """No-op by default; override if the bridge keeps its own history."""

    def reset(self) -> None:
        """Clear template-held state; extend to clear framework state."""
        self._last_output = None
