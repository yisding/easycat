"""BridgeTemplate — starter base class for new agent bridges.

The :class:`~easycat.integrations.agents.base.ExternalAgentBridge`
protocol is five methods, and the shipped bridges run 1,000+ lines
because they translate large framework event vocabularies.  The
*boilerplate*, however, is identical everywhere.  ``BridgeTemplate``
owns it so a new bridge author implements exactly three things:

1. :meth:`stream_events` — translate one framework turn into
   :class:`~easycat.integrations.agents.base.AgentBridgeEvent` items
   (event streaming).
2. :meth:`truncate_reply` — cut the last assistant message down to what
   the user heard before they interrupted.
3. :meth:`snapshot_state` — a JSON-safe snapshot of framework state.

Everything else is inherited:

- the :meth:`invoke` cursor lifecycle, including the ``BaseException``
  / ``safe_exit_cursor`` cleanup arm that keeps the recorder's strict
  enter/exit stack invariant intact when ``AgentRunner`` cancels a
  timed-out turn;
- the public :meth:`apply_interruption`, which writes the journal records
  around :meth:`truncate_reply`
  (see :func:`~easycat.integrations.agents.journal_interruption`);
- :meth:`_serialize_framework_state`, a secret-scrubbed JSON
  serialization of :meth:`snapshot_state` for artifact storage;
- safe no-op history methods (:meth:`append_note`,
  :meth:`replace_last_assistant_text`, :meth:`reset`).

Minimal example::

    from easycat.integrations.agents import (
        AgentBridgeEvent, BridgeTemplate, FrameworkStateSnapshot,
    )

    class MyFrameworkBridge(BridgeTemplate):
        def __init__(self, agent) -> None:
            super().__init__(display_name=type(agent).__name__)
            self._agent = agent

        async def stream_events(self, turn_input, recorder, cancel_token):
            async for chunk in self._agent.stream(turn_input.text):
                yield AgentBridgeEvent(kind="text_delta", text=chunk)

        def truncate_reply(self, delivered_text: str) -> None:
            self._agent.truncate(delivered_text)

        def snapshot_state(self) -> FrameworkStateSnapshot:
            return FrameworkStateSnapshot(
                fields={"history_len": len(self._agent.history)},
                kind="my_framework",
            )

Pair a finished bridge with
:func:`~easycat.integrations.agents._factory.register_agent_detector`
so ``EasyConfig(agent=my_framework_obj)`` picks it up automatically.
``GenericWorkflowBridge`` is built on this template and is the
in-tree reference implementation.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any, ClassVar
from uuid import uuid4

from easycat.cancel import CancelToken
from easycat.integrations.agents._helpers import aclose_quietly
from easycat.integrations.agents._interruption import journal_interruption
from easycat.integrations.agents._state_serialization import serialize_framework_state
from easycat.integrations.agents._text_stream import AgentTextStream
from easycat.integrations.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    ExecutionCursor,
    FrameworkStateSnapshot,
    UnitKind,
)


class BridgeTemplate:
    """Concrete base class owning the boilerplate every bridge repeats.

    Subclasses implement :meth:`stream_events`, :meth:`truncate_reply`, and
    :meth:`snapshot_state`; everything else (cursor lifecycle, the
    interruption journal records, scrubbed state serialization, safe
    no-op history methods) is inherited.  Matches the ``STTBase`` /
    ``TTSBase`` precedent: protocol for the contract, base class for
    the shared plumbing.

    Optional extension surface: bridges that consume session-level
    ``mcp_servers`` / ``model`` / ``api_key`` settings may additionally
    implement ``configure_runtime`` — see the *configure_runtime
    contract* section of
    ``docs/teaching/14-bring-your-own-agent/README.md``.  It is not a
    protocol member (and not defined here) because
    ``ExternalAgentBridge`` is ``@runtime_checkable`` and most bridges
    legitimately omit it.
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
            entered_at=time.monotonic_ns(),
            committable=False,
        )
        accumulated = AgentTextStream()
        # ``turn_cursor`` centralizes the enter → error → BaseException →
        # clean-exit ordering.  The ``BaseException`` arm matters because the
        # default ``AgentRunner`` enforces its timeout by cancelling the pending
        # ``__anext__()`` (and calling ``aclose()``), injecting
        # ``asyncio.CancelledError`` / ``GeneratorExit`` here; the cm closes the
        # still-open turn cursor defensively before re-raising.
        with recorder.turn_cursor(cursor):
            self._last_output = None
            self.on_turn_start(turn_input, recorder)
            stream = self.stream_events(turn_input, recorder, cancel_token)
            try:
                async for ev in stream:
                    accumulated.apply(ev)
                    yield ev
            finally:
                # ``async for`` does not forward an early consumer
                # ``aclose()`` (barge-in ``GeneratorExit``) into the delegated
                # author generator; close it explicitly so its cleanup runs
                # synchronously before a follow-up ``apply_interruption()``.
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
