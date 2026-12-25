"""Open a turn when the caller starts to speak: end the last one, and start the STT."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from easycat._internal.log_context import bind_turn, reset_turn
from easycat._internal.teardown_budgets import (
    SESSION_STT_REJECTION_CLEANUP_CANCEL_GRACE_TIMEOUT_S,
    SESSION_STT_REJECTION_CLEANUP_JOIN_TIMEOUT_S,
)
from easycat.cancel import CancelToken
from easycat.events import Error, ErrorStage, TurnStarted, _is_turn_started_observation
from easycat.session._turn_context import TurnContext
from easycat.session.turn_manager import TurnPublication

if TYPE_CHECKING:
    from easycat.session._application_turns import ApplicationTurns
    from easycat.session._preemptive import PreemptiveReply
    from easycat.session._turn_parts import TurnParts

logger = logging.getLogger(__name__)


class TurnStart:
    """Makes a turn of the caller the current one, or rejects it.

    The turn manager decides that a turn starts, and hands over a publication. A second
    turn can start while this one waits for the STT provider. So after each wait the
    publication is asked again whether it still owns the turn.
    """

    def __init__(
        self,
        parts: TurnParts,
        *,
        preemptive: PreemptiveReply,
        application_turns: ApplicationTurns,
    ) -> None:
        self._preemptive = preemptive
        self._application_turns = application_turns
        self._stt = parts.stt
        self._stt_provider = parts.wiring.stt
        self._stt_stage = parts.stt_stage
        self._tts = parts.tts
        self._audio_input = parts.audio_input
        self._turn = parts.turn
        self._turn_manager = parts.turn_manager
        self._run_ctx = parts.run_ctx
        self._runtime_scope = parts.runtime_scope
        self._is_running = parts.wiring.is_running
        self._reset_turn_state = parts.wiring.reset_turn_state
        self._emit = parts.wiring.emit

    async def on_turn_started(self, event: TurnStarted) -> None:
        """Start a turn for a ``TurnStarted`` that the turn manager did not make."""
        if _is_turn_started_observation(event) or self._application_turns.owns(event.turn_id):
            return
        turn_id = event.turn_id or f"turn-{uuid4().hex[:8]}"
        await self.on_turn_publication(
            TurnPublication(
                source="hand_built",
                session_id=event.session_id,
                turn_id=turn_id,
                cancel_token=self._turn_manager.cancel_token or CancelToken(),
                activity=self._turn_manager.capture_activity(),
            )
        )

    async def on_turn_publication(
        self,
        publication: TurnPublication,
    ) -> TurnPublication:
        """Open the turn, and the STT stream for it, before anyone hears ``TurnStarted``.

        Returns the publication marked as rejected when the turn cannot start.
        """
        if publication.source not in {"voice", "hand_built"}:
            return publication
        if not self._is_running():
            return replace(publication, admission_rejected=True)
        if not await self._prepare_turn_publication(publication):
            return replace(publication, admission_rejected=True)

        cancel_token = publication.cancel_token or CancelToken()
        turn = self._turn.begin(publication.turn_id, cancel_token)
        identity = self._turn.capture_identity()
        publication = replace(publication, identity=identity)
        self._preemptive.begin_turn(identity)
        turn_token = bind_turn(turn.id)
        startup_cleanup_joined = False
        try:
            self._audio_input.reset_speech_detection()
            self._tts.set_playback_suppressed(False)

            stt = self._stt_provider()
            self._stt.begin_stream_attempt()
            await stt.start_stream()
            if not publication.owns(turn):
                _, cancellation = await self._cleanup_rejected_stt_start(publication, turn)
                startup_cleanup_joined = True
                self._raise_rejected_start_cancellation(publication, cancellation)
                return replace(publication, admission_rejected=True)
            self._stt.mark_active()

            # What the caller said before the VAD noticed goes first. The consumer
            # starts after it, so a failure here leaves no consumer behind.
            for chunk in self._turn_manager.turn_audio:
                await self._stt_stage.execute(chunk, self._run_ctx, turn)
                if not publication.owns(turn):
                    _, cancellation = await self._cleanup_rejected_stt_start(publication, turn)
                    startup_cleanup_joined = True
                    self._raise_rejected_start_cancellation(publication, cancellation)
                    return replace(publication, admission_rejected=True)
                turn.stt_has_uncommitted_audio = True

            self._stt.start_event_loop(identity)
        except asyncio.CancelledError:
            if not startup_cleanup_joined:
                await self._cleanup_rejected_stt_start(publication, turn)
            # The turn manager gets no return value to learn this from.
            self._rollback_rejected_start_activity(publication)
            raise
        except Exception as exc:
            logger.exception("Failed to start STT stream")
            _, cancellation = await self._cleanup_rejected_stt_start(publication, turn)
            self._raise_rejected_start_cancellation(
                publication,
                cancellation,
                cause=exc,
            )
            # Last, because a handler of this event can raise.
            await self._emit(Error(exception=exc, stage=ErrorStage.STT))
            return replace(publication, admission_rejected=True)
        finally:
            reset_turn(turn_token)
        return publication

    async def _prepare_turn_publication(self, publication: TurnPublication) -> bool:
        """End the previous turn. Returns whether this one may still start."""
        await self._preemptive.cancel()
        if publication.activity is None or not publication.activity.guard():
            return False

        prev = self._turn.current
        if prev and not prev.cancel_token.is_cancelled:
            prev.cancel_token.cancel()

        if self._stt.requires_successor_handoff:
            # A barge-in does not wait for the provider's cleanup, and the provider
            # takes no new stream until the old one is closed.
            if (await self._stt.cancel(prev)) is False:
                return False
        else:
            self._stt.cancel_scheduled()
            self._stt.cancel_inflight()
            self._stt.resolve_pending(prev, "")

        # A newer turn can have started during the wait.
        return publication.activity.guard()

    async def _cleanup_rejected_stt_start(
        self,
        publication: TurnPublication,
        turn: TurnContext,
    ) -> tuple[bool, asyncio.CancelledError | None]:
        """Close the half-open STT stream of a turn that does not start.

        Returns whether the stream is closed, and a cancellation that arrived
        meanwhile for the caller to raise. That cancellation shortens the wait: a
        provider that never finishes must not hold up ``stop(force=True)``.
        """
        cleanup = asyncio.create_task(
            self._stt.cancel(turn),
            name=f"stt-start-rejection-cleanup-{turn.id}",
        )
        cleanup.add_done_callback(self._runtime_scope.log_task_exception)
        cancellation: asyncio.CancelledError | None = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    cancellation = cancellation or exc
                    break
                continue
            except Exception:  # noqa: BLE001 - inspect cleanup task result below
                break

        if cancellation is not None and not cleanup.done():
            cancellation = await self._join_cancelled_stt_cleanup(cleanup, cancellation)

        cleanup_complete = self._settled_stt_cleanup_result(cleanup)
        if cleanup_complete and publication.owns(turn):
            self._reset_turn_state()
        return cleanup_complete, cancellation

    @staticmethod
    async def _join_cancelled_stt_cleanup(
        cleanup: asyncio.Task[bool],
        cancellation: asyncio.CancelledError,
    ) -> asyncio.CancelledError:
        """Give the cleanup a last, limited time to finish."""
        try:
            done, _ = await asyncio.wait(
                {cleanup},
                timeout=SESSION_STT_REJECTION_CLEANUP_JOIN_TIMEOUT_S,
            )
            if not done:
                cleanup.cancel()
                await asyncio.wait(
                    {cleanup}, timeout=SESSION_STT_REJECTION_CLEANUP_CANCEL_GRACE_TIMEOUT_S
                )
        except asyncio.CancelledError:
            if not cleanup.done():
                cleanup.cancel()
        return cancellation

    @staticmethod
    def _settled_stt_cleanup_result(cleanup: asyncio.Task[bool]) -> bool:
        """Whether the cleanup finished and closed the stream."""
        if not cleanup.done():
            logger.warning(
                "STT teardown after rejected start exceeded its cancellation join "
                "budget; cleanup task %s remains observed in the background",
                cleanup.get_name(),
            )
            return False
        try:
            return cleanup.result()
        except asyncio.CancelledError:
            logger.debug("STT teardown after rejected start was cancelled")
        except Exception:
            logger.debug("STT teardown after rejected start raised", exc_info=True)
        return False

    def _rollback_rejected_start_activity(self, publication: TurnPublication) -> None:
        """Reset the turn manager, unless a newer turn has it by now."""
        if publication.activity is not None and publication.activity.guard():
            self._turn_manager.reset()

    def _raise_rejected_start_cancellation(
        self,
        publication: TurnPublication,
        cancellation: asyncio.CancelledError | None,
        *,
        cause: BaseException | None = None,
    ) -> None:
        """Raise the cancellation that arrived during the cleanup, if there was one."""
        if cancellation is None:
            return
        self._rollback_rejected_start_activity(publication)
        if cause is not None:
            raise cancellation from cause
        raise cancellation
