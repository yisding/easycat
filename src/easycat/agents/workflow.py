"""Run your own orchestration code, an object with ``on_user_turn()``, as the agent."""

from __future__ import annotations

import inspect
import logging
from collections.abc import AsyncIterable, AsyncIterator
from typing import Any

from easycat._internal.concurrency import aclose_quietly
from easycat.agents._helpers import pass_note_to_hook
from easycat.agents._state_serialization import serialize_framework_state
from easycat.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    BridgeInputError,
    FrameworkStateSnapshot,
    ShallowModeInterruptionError,
)
from easycat.agents.template import BridgeTemplate
from easycat.cancel import CancelToken
from easycat.journal.records import ErrorInfo

logger = logging.getLogger(__name__)


def check_workflow(workflow: Any) -> None:
    """Raise :class:`BridgeInputError` if the bridge cannot call ``workflow``.

    A wrong signature would otherwise fail on every turn, in the middle of a call.
    """
    on_user_turn = getattr(workflow, "on_user_turn", None)
    if not callable(on_user_turn):
        raise BridgeInputError(
            "Workflow must implement on_user_turn(). "
            "See GenericWorkflowBridge docs for the supported signatures."
        )
    parameters = inspect.signature(on_user_turn).parameters
    supplied = {"recorder", "cancel_token"} if "recorder" in parameters else set()
    if not supplied and hasattr(workflow, "on_user_turn_streaming"):
        on_user_turn = workflow.on_user_turn_streaming
        parameters = inspect.signature(on_user_turn).parameters
    name = getattr(on_user_turn, "__name__", "on_user_turn")

    required = [
        parameter
        for parameter in parameters.values()
        if parameter.default is parameter.empty
        and parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
        and parameter.name not in supplied
    ]
    keyword_only = [p.name for p in required if p.kind is p.KEYWORD_ONLY]
    positional_count = len(required) - len(keyword_only)
    if positional_count > 1:
        raise BridgeInputError(
            f"{name}() has {positional_count} required positional parameters, but "
            "GenericWorkflowBridge passes only the text. Give the others a default."
        )
    if "cancel_token" in keyword_only:
        raise BridgeInputError(
            f"{name}() requires cancel_token, which GenericWorkflowBridge passes only in "
            "deep mode. Add a recorder parameter to on_user_turn() to choose deep mode, or "
            "give cancel_token a default."
        )
    if keyword_only:
        raise BridgeInputError(
            f"{name}() requires {', '.join(keyword_only)}, which GenericWorkflowBridge "
            "does not pass. Give each of these parameters a default."
        )


class GenericWorkflowBridge(BridgeTemplate):
    """Bridge for user-defined orchestration code.

    The signature of the workflow chooses one of two modes:

    - **Shallow**: ``on_user_turn(text)`` returns the reply, or an async iterator of its
      parts. If there is an ``on_user_turn_streaming(text)``, it answers instead.
    - **Deep**: ``on_user_turn(text, *, recorder, cancel_token)``. The workflow records its
      own steps, and can stop when the user interrupts. ``cancel_token`` is optional.

    After an interruption, ``apply_interruption(delivered_text)`` of the workflow is
    called with the part of the reply that the user heard. Give it a ``note=None``
    parameter to support ``interruption_mode="message"``: the note is then text for the
    history, and the reply stays as it is. A shallow workflow without this method raises
    :class:`ShallowModeInterruptionError`, since only the workflow knows its history.
    """

    TURN_UNIT_ID_PREFIX = "workflow"

    def __init__(
        self,
        workflow: Any,
        *,
        display_name: str | None = None,
    ) -> None:
        super().__init__(display_name=display_name or type(workflow).__name__)
        self._workflow = workflow

        check_workflow(workflow)
        parameters = inspect.signature(workflow.on_user_turn).parameters
        self._deep_mode = "recorder" in parameters
        self._accepts_cancel_token = "cancel_token" in parameters
        self._mcp_warning_emitted = False
        self.interruption_kind = (
            "interrupt_workflow_override"
            if hasattr(workflow, "apply_interruption")
            else "interrupt_cancel_token"
        )

    @property
    def deep_mode(self) -> bool:
        return self._deep_mode

    # ── BridgeTemplate hooks ──────────────────────────────────────

    def on_turn_start(self, turn_input: AgentTurnInput, recorder: AgentRecorder) -> None:
        # Emit one-time warning if MCP servers configured on shallow workflow.
        if not self._mcp_warning_emitted and not self._deep_mode and recorder.context.mcp_servers:
            self._mcp_warning_emitted = True
            recorder.record_framework_error(
                ErrorInfo(
                    type="MCPShallowModeWarning",
                    message=(
                        f"MCP servers {list(recorder.context.mcp_servers)!r} "
                        "configured but GenericWorkflowBridge is in shallow mode. "
                        "MCP wiring is not supported in shallow mode — convert "
                        "to deep mode to use MCP servers."
                    ),
                )
            )

    async def stream_events(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        result = self._call_workflow(turn_input.text, recorder, cancel_token)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, AsyncIterable):
            self._last_output = result
            text = self._extract_text(result)
            if text:
                yield AgentBridgeEvent(kind="text_delta", text=text)
            return
        # Streamed text is no structured output, so ``_last_output`` stays unset: a
        # barge-in would otherwise present a part of the reply as the whole.
        try:
            async for chunk in result:
                if cancel_token and cancel_token.is_cancelled:
                    break
                if chunk:
                    yield AgentBridgeEvent(kind="text_delta", text=str(chunk))
        finally:
            await aclose_quietly(result)

    def _call_workflow(
        self, text: str, recorder: AgentRecorder, cancel_token: CancelToken | None
    ) -> Any:
        if self._deep_mode:
            kwargs: dict[str, Any] = {"recorder": recorder}
            if self._accepts_cancel_token:
                kwargs["cancel_token"] = cancel_token
            return self._workflow.on_user_turn(text, **kwargs)
        if hasattr(self._workflow, "on_user_turn_streaming"):
            return self._workflow.on_user_turn_streaming(text)
        return self._workflow.on_user_turn(text)

    def snapshot_state(self) -> FrameworkStateSnapshot:
        fields: dict[str, Any] = {
            "display_name": self._display_name,
            "mode": "deep" if self._deep_mode else "shallow",
        }
        if hasattr(self._workflow, "snapshot_state"):
            try:
                ws = self._workflow.snapshot_state()
                if isinstance(ws, dict):
                    fields["workflow_state"] = ws
            except Exception:  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                pass
        return FrameworkStateSnapshot(
            fields=fields,
            kind="generic_workflow",
        )

    def _serialize_framework_state(self) -> bytes:
        """Serialize workflow state for artifact storage.

        Prefer the workflow's own ``snapshot_state()`` when available so
        user code decides what is safe to persist.  The fallback path
        walks ``__dict__`` but scrubs values whose keys look like
        credentials — artifacts end up in debug bundles that can be
        shared, so a blanket ``__dict__`` dump would otherwise leak API
        keys and auth headers stored on the workflow object.
        """
        from easycat.journal.sanitize import _is_secret_name

        try:
            state: dict[str, Any] | None = None
            if hasattr(self._workflow, "snapshot_state"):
                try:
                    ws = self._workflow.snapshot_state()
                    if isinstance(ws, dict):
                        state = ws
                except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
                    state = None
            if state is None:
                raw = getattr(self._workflow, "__dict__", {})
                if isinstance(raw, dict):
                    # Stricter than the serializer, which would keep names such as ``authtoken``:
                    # this is everything the object has.
                    state = {k: v for k, v in raw.items() if not _is_secret_name(str(k))}
                else:
                    state = {}
            return serialize_framework_state(state)
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return b"{}"

    def apply_interruption(
        self,
        delivered_text: str,
        *,
        note: str | None = None,
        recorder: AgentRecorder | None = None,
    ) -> None:
        if note is not None:
            pass_note_to_hook(self._workflow, delivered_text, note)
            return
        if not self._deep_mode and not hasattr(self._workflow, "apply_interruption"):
            raise ShallowModeInterruptionError(
                "Interruption is not supported in GenericWorkflowBridge "
                "shallow mode. Convert the workflow to deep mode by adding "
                "a `recorder: AgentRecorder` parameter to `on_user_turn`, "
                "or implement `workflow.apply_interruption(delivered_text)` "
                "on the workflow object itself."
            )
        super().apply_interruption(delivered_text, recorder=recorder)

    def truncate_reply(self, delivered_text: str) -> None:
        if hasattr(self._workflow, "apply_interruption"):
            self._workflow.apply_interruption(delivered_text)
        else:
            # Deep mode without explicit apply_interruption — best-effort.
            logger.debug(
                "Deep-mode workflow %s has no apply_interruption; relying on cancel_token",
                self._display_name,
            )

    def reset(self) -> None:
        if hasattr(self._workflow, "reset"):
            self._workflow.reset()
        elif hasattr(self._workflow, "clear_history"):
            self._workflow.clear_history()
        super().reset()

    # ── History post-processing ──────────────────────────────────

    def replace_last_assistant_text(self, text: str) -> None:
        """Delegate to the workflow if it supports history rewrites."""
        fn = getattr(self._workflow, "replace_last_assistant_text", None)
        if callable(fn):
            try:
                fn(text)
            except Exception:
                logger.debug("Workflow replace_last_assistant_text failed", exc_info=True)

    # ── Helpers ──────────────────────────────────────────────────

    def _extract_text(self, result: Any) -> str:
        if isinstance(result, str):
            return result
        if hasattr(result, "text"):
            return str(result.text)
        return str(result) if result is not None else ""
