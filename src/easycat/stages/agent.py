"""AgentStage — wraps an :class:`ExternalAgentBridge` with journal recording."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Callable
from typing import Any, Literal
from uuid import uuid4

from easycat._turn_context import TurnContext
from easycat.integrations.agents._agent_runner import (
    AgentRunner,
    PreparedAgentResponse,
    close_stream_after_done,
)
from easycat.integrations.agents._factory import auto_adapt_agent
from easycat.integrations.agents._helpers import aclose_quietly
from easycat.integrations.agents._recorder import JournalAgentRecorder
from easycat.integrations.agents._text_stream import AgentTextStream
from easycat.integrations.agents.base import (
    AgentBridgeEvent,
    AgentRecorder,
    AgentTurnInput,
    ExternalAgentBridge,
    NullAgentRecorder,
    RecorderContext,
)
from easycat.runtime.context import RunContext
from easycat.runtime.replay import ReplayCassette, ReplayFidelity, ReplaySpec
from easycat.stages._provider_stage import (
    ProviderStage,
    replay_override,
    replay_recorded_output,
)
from easycat.stages.base import journal_append_event, live_replay_input

_TEXT_KINDS = frozenset({"text_delta", "text_replace", "done"})


def _delta_data(event: AgentBridgeEvent) -> dict[str, Any] | None:
    """Return the ``agent_delta`` data for *event*, or ``None`` when it is not recorded."""
    if event.kind in {"text_delta", "text_replace"}:
        data = {"type": event.kind.upper(), "text": event.text}
        return data if event.part_index is None else {**data, "part_index": event.part_index}
    if event.kind == "done" and event.text:
        return {"type": "DONE", "text": event.text}
    if event.kind == "tool_started" and event.tool_name:
        return {"type": "TOOL_STARTED", "tool_name": event.tool_name, "call_id": event.call_id}
    if event.kind == "tool_result":
        return {"type": "TOOL_RESULT", "call_id": event.call_id, "result": event.result}
    return None


class AgentStage(ProviderStage):
    """Stage wrapper around an :class:`ExternalAgentBridge`.

    ``execute_streaming`` drives ``bridge.invoke()`` and journals a
    ``stage_start``, an ``agent_delta`` per text or tool event, and a
    ``stage_complete`` with the whole response. ``execute`` drives the same
    stream and returns the response text.
    """

    name = "agent"
    surface = "agent_bridge"

    def __init__(self, provider: Any, *, mcp_servers: tuple[str, ...] = ()) -> None:
        super().__init__(self._adapt_provider(provider))
        self._mcp_servers = mcp_servers
        # Shadow history forwarded as ``turn_input.context`` when the
        # provider is a raw bridge (not wrapped in :class:`AgentRunner`).
        # AgentRunner already tracks its own history and forwards it, so
        # we avoid double-tracking when wrap_agent=True.  With
        # wrap_agent=False, the bridge would otherwise see ``context=[]``
        # on every turn.
        self._tracks_history = self._should_track_history(self._provider)
        self._history: list[dict[str, str]] = []
        self._history_epoch = 0

    @staticmethod
    def _adapt_provider(provider: Any) -> ExternalAgentBridge:
        adapted = auto_adapt_agent(provider)
        if isinstance(adapted, ExternalAgentBridge):
            return adapted

        # Safety net: plain objects with ``async run(text) -> str`` are
        # wrapped in a default-config AgentRunner so direct Session or
        # AgentStage construction keeps working.  ``create_session`` /
        # ``create_text_session`` wrap earlier with the user's
        # ``agent_runner`` config, so this fallback only applies to
        # ``wrap_agent=False`` paths and direct AgentStage users.
        run_fn = getattr(adapted, "run", None)
        if callable(run_fn) and not isinstance(adapted, type):
            return AgentRunner(adapted)

        raise TypeError(
            "AgentStage.provider must implement ExternalAgentBridge "
            f"after auto_adapt_agent() (got {type(provider).__name__}). "
            "Wrap it in AgentRunner or implement the bridge protocol."
        )

    @staticmethod
    def _should_track_history(provider: ExternalAgentBridge) -> bool:
        return not isinstance(provider, AgentRunner)

    def reset_history(self) -> None:
        """Clear the stage-owned shadow history for raw bridge providers."""
        self._history.clear()
        self._history_epoch += 1

    def set_provider(self, provider: Any) -> None:
        """Replace the bridge and discard shadow history from the old provider."""
        self._provider = self._adapt_provider(provider)
        self._tracks_history = self._should_track_history(self._provider)
        self.reset_history()

    @property
    def supports_preemptive_generation(self) -> bool:
        """Whether the provider can prepare a voice response transactionally."""
        return bool(
            isinstance(self._provider, AgentRunner)
            and self._provider.supports_preemptive_generation
        )

    @property
    def preemptive_max_retries(self) -> int:
        """Maximum preemptive attempts allowed for one voice turn."""
        if isinstance(self._provider, AgentRunner):
            return self._provider.preemptive_max_retries
        return 0

    async def prepare_preemptive(self, input: Any, turn: TurnContext) -> PreparedAgentResponse:
        """Prepare a simple-agent response without committing conversation state."""
        if not isinstance(self._provider, AgentRunner):
            raise RuntimeError("agent provider does not support preemptive generation")  # noqa: TRY004 domain-specific validation error
        input_text = input if isinstance(input, str) else str(input)
        return await self._provider.prepare_response(
            AgentTurnInput.from_text(input_text, turn_id=turn.id)
        )

    def _make_recorder(self, turn_id: str | None, ctx: RunContext) -> AgentRecorder:
        recording = ctx.journal is not None or ctx.artifact_store is not None
        context = RecorderContext(
            run_id=f"run-{uuid4().hex[:8]}" if recording else "null",
            session_id=ctx.session_id,
            turn_id=turn_id,
            mcp_servers=self._mcp_servers,
        )
        if not recording:
            return NullAgentRecorder(context)
        return JournalAgentRecorder(
            journal=ctx.journal, artifact_store=ctx.artifact_store, context=context
        )

    # ── Execution ───────────────────────────────────────────────

    async def execute(self, input: Any, ctx: RunContext, turn: TurnContext) -> str:
        """Drive a full turn and return the accumulated text response."""
        accumulated = AgentTextStream()
        async for event in self.execute_streaming(input, ctx, turn):
            if event.kind == "done" and event.text:
                accumulated.replace_final(event.text)
            else:
                accumulated.apply(event)
        return accumulated.text

    async def execute_streaming(
        self,
        input: Any,
        ctx: RunContext,
        turn: TurnContext,
        *,
        cancel_token: Any | None = None,
        system_prefix: str | None = None,
        prepared_response: PreparedAgentResponse | None = None,
        input_role: Literal["system", "user"] = "user",
        commit_guard: Callable[[], bool] | None = None,
    ) -> AsyncGenerator[AgentBridgeEvent, None]:
        """Drive ``bridge.invoke()`` while journaling a stage_start/complete.

        ``system_prefix`` is an optional system-role message prepended
        to ``turn_input.context``; Session uses it to surface caller-ID
        metadata when ``caller_id_exposure == "system_message"``.
        """
        bridge = self._provider
        history_epoch = self._history_epoch
        input_text = input if isinstance(input, str) else str(input)
        state_before = self.snapshot_state() if ctx.journal is not None else None
        start_sequence = None
        if ctx.journal is not None:
            start_sequence = journal_append_event(
                ctx,
                stage=self.name,
                name="stage_start",
                turn_id=turn.id,
                state_before=state_before,
                data_extra={"input": input_text},
            )

        recorder = self._make_recorder(turn.id, ctx)
        base_context = list(self._history) if self._tracks_history else []
        if (
            not self._tracks_history
            and system_prefix
            and isinstance(bridge, AgentRunner)
            and bridge.is_bridge
        ):
            # AgentRunner owns history for wrapped bridges.  A transient
            # system prefix must augment that history, not replace it.
            base_context = list(bridge.history)
        if system_prefix:
            # System messages prepended by Session are transient — they
            # describe the current turn's environment (caller ID, etc.)
            # and must not be folded into the stage's shadow history,
            # otherwise they'd repeat on every subsequent turn.
            base_context = [{"role": "system", "content": system_prefix}, *base_context]
        turn_input = AgentTurnInput.from_text(
            input_text,
            context=base_context if (self._tracks_history or system_prefix) else None,
            turn_id=turn.id,
            role=input_role,
        )

        accumulated = AgentTextStream()
        errored = False
        started = time.perf_counter()
        try:
            with self._span_if_tracing("easycat.agent.invoke"):
                if prepared_response is not None:
                    if not isinstance(bridge, AgentRunner):
                        raise RuntimeError("prepared response requires AgentRunner")
                    if prepared_response.input_text != input_text:
                        raise RuntimeError("prepared response transcript does not match input")
                    stream = bridge.invoke_prepared(
                        prepared_response,
                        recorder,
                        cancel_token,
                        commit_guard=commit_guard,
                    )
                elif isinstance(bridge, AgentRunner):
                    stream = bridge.invoke(
                        turn_input,
                        recorder,
                        cancel_token,
                        commit_guard=commit_guard,
                    )
                else:
                    stream = bridge.invoke(turn_input, recorder, cancel_token)
                try:
                    async for event in stream:
                        if commit_guard is not None and not commit_guard():
                            break
                        # A cancelled turn's text was never heard, so it is not recorded.
                        # Tool events are: the tool did run.
                        cancelled = bool(cancel_token and cancel_token.is_cancelled)
                        delta = _delta_data(event)
                        is_text = event.kind in _TEXT_KINDS
                        if ctx.journal is not None and delta and not (is_text and cancelled):
                            # Record before yielding. A consumer that goes away
                            # (a disconnect or cancellation) resumes this
                            # generator with ``GeneratorExit``, so code after the
                            # yield may never run for text already handed on.
                            journal_append_event(
                                ctx,
                                stage=self.name,
                                name="agent_delta",
                                turn_id=turn.id,
                                data_extra=delta,
                            )
                        if event.kind == "done":
                            if event.text and not cancelled:
                                accumulated.replace_final(event.text)
                            await close_stream_after_done(stream)
                            yield event
                            return
                        if is_text and not cancelled:
                            accumulated.apply(event)
                        yield event
                finally:
                    # Forward an early consumer close (a barge-in ``aclose()``
                    # injects ``GeneratorExit`` at a ``yield event`` above) down
                    # into ``bridge.invoke()``.  ``async for`` does not do this
                    # on its own, so without it the wrapped bridge is left
                    # suspended and only GC-finalized, letting its
                    # ``BaseException`` cleanup (which persists the partial
                    # turn) race the next ``apply_interruption()``.  On normal
                    # completion the stream is already drained via
                    # ``close_stream_after_done`` so this is a no-op.
                    await aclose_quietly(stream)
        except Exception as exc:
            errored = True
            self._record_failure(exc, ctx, turn.id, started=started, sequence=start_sequence)
            raise
        finally:
            self._record_latency(started, "fail" if errored else "pass")
            # Use a finally block so shadow history is updated even when
            # the consumer breaks out of the stream early (e.g. send_text
            # stops iterating on the ``done`` event — triggering
            # ``GeneratorExit`` at the yield above).
            if not errored:
                elapsed_ms = (time.perf_counter() - started) * 1000
                # Cancellation can arrive while a terminal bridge stream is
                # being drained after its ``done`` event. Recheck at the
                # commit boundary so unheard terminal text cannot enter the
                # raw-bridge shadow history or stage completion record.
                final_text = (
                    ""
                    if (cancel_token and cancel_token.is_cancelled)
                    or (commit_guard is not None and not commit_guard())
                    else accumulated.text
                )
                if (
                    self._tracks_history
                    and input_role != "system"
                    and self._provider is bridge
                    and self._history_epoch == history_epoch
                    and final_text
                ):
                    # Record the turn in shadow history so the next
                    # ``invoke()`` forwards it as ``turn_input.context``
                    # for raw bridges that rely on explicit conversation
                    # state.
                    self._history.append({"role": "user", "content": input_text})
                    self._history.append({"role": "assistant", "content": final_text})
                if ctx.journal is not None:
                    journal_append_event(
                        ctx,
                        stage=self.name,
                        name="stage_complete",
                        turn_id=turn.id,
                        state_before=state_before,
                        state_after=self.snapshot_state(),
                        data_extra={"response": final_text, "elapsed_ms": elapsed_ms},
                    )

    # ── Changes to the agent's conversation ─────────────────────
    #
    # These go through the stage, not straight to the bridge, so the journal
    # shows what the agent was made to remember after a barge-in.

    def apply_interruption(
        self, delivered_text: str, mode: Any, *, ctx: RunContext, turn_id: str | None = None
    ) -> None:
        """Rewrite the interrupted reply to what was heard; the bridge records each step."""
        recorder = self._make_recorder(turn_id, ctx)
        self._provider.apply_interruption(delivered_text, mode, recorder=recorder)

    def append_interruption_note(
        self, note: str, *, ctx: RunContext, turn_id: str | None = None
    ) -> None:
        """Tell the agent it was interrupted, and journal the note."""
        journal_append_event(
            ctx,
            stage=self.name,
            name="interruption_note",
            turn_id=turn_id,
            data_extra={"note": note},
        )
        self._provider.append_interruption_note(note)

    def replace_last_assistant_text(
        self, text: str, *, ctx: RunContext, turn_id: str | None = None
    ) -> None:
        """Replace the agent's last reply with the cleaned text, and journal it."""
        journal_append_event(
            ctx,
            stage=self.name,
            name="replace_last_assistant_text",
            turn_id=turn_id,
            data_extra={"text": text},
        )
        self._provider.replace_last_assistant_text(text)

    def replay(
        self,
        spec: ReplaySpec,
        cassette: ReplayCassette | None = None,
    ) -> Any:
        """Replay Agent stage.

        ``ARTIFACT`` returns the captured final response.  ``SIMULATED``
        returns the sequence of captured bridge events so downstream
        stages can be driven without calling the live LLM.  ``LIVE``
        returns the captured user input so the caller can re-run the
        bridge on a fresh agent.
        """
        if spec.fidelity is ReplayFidelity.LIVE:
            return live_replay_input(spec, cassette, source="data_input")

        if spec.fidelity is ReplayFidelity.SIMULATED:
            if spec.overrides.keys() & {"events", "result"}:
                return replay_override(spec, "events")
            for name in ("agent_delta", "bridge_event"):
                records = cassette.records_named(name) if cassette is not None else ()
                if records:
                    return [record.get("data") for record in records]
            return None

        # ARTIFACT
        return replay_recorded_output(spec, cassette, "response", "text", "result", blob="last")
