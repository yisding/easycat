"""Start a session, and stop it in an order that loses nothing.

:meth:`SessionLifecycle.stop` lets the bot finish what it is saying, or with ``force``
cancels it. It then takes the session down from the caller's end: the audio loops, the
transport, the agent, the providers, and the journal last, so that every step before it
is on record.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Token
from typing import TYPE_CHECKING, Any

from easycat._internal import telemetry
from easycat._internal.log_context import bind_session, reset_session
from easycat._internal.task_cohort import RuntimeCohortSignal, RuntimeTaskAction
from easycat._internal.task_scope import BackgroundTaskScope
from easycat._internal.teardown_budgets import (
    SESSION_FORCE_START_LOCK_TIMEOUT_S,
    SESSION_GRACEFUL_PROMPT_TIMEOUT_S,
    SESSION_GRACEFUL_SPOKEN_TURN_TIMEOUT_S,
    SESSION_LEAVE_CALL_TIMEOUT_S,
    SESSION_SUPERSEDED_STOP_TIMEOUT_S,
)
from easycat.providers import (
    aclose_if_supported,
    close_if_supported,
    rollback_warmup_if_supported,
)
from easycat.session._cancellation import BARGE_IN_CLEANUP_TASK
from easycat.session._types import SUPERVISOR_STREAM_COHORT
from easycat.session.turn_manager import TurnManagerState

if TYPE_CHECKING:
    from easycat.session._session import Session

logger = logging.getLogger(__name__)

# How often a graceful stop checks whether the reply is still worth waiting for.
_REPLY_POLL_S = 0.02


class SessionLifecycle:
    """Runs ``start()`` and ``stop()``, one at a time, whoever calls them.

    The session holds the flags that everybody reads (``_is_running``, ``_stopping``,
    ``_closed``); this is what changes them.
    """

    def __init__(self, session: Session) -> None:
        self._session = session
        self._start_lock = asyncio.Lock()
        self._start_task: asyncio.Task[Any] | None = None
        self._stop_task: asyncio.Task[Any] | None = None
        self._stop_force = False
        # The reply a graceful stop is waiting for has itself called ``stop()``.
        self._reply_waits_for_stop = False
        self.cleanup_error: Exception | None = None
        self._observability_active = False
        self._log_token: Token[str | None] | None = None
        self._leaving_call = BackgroundTaskScope(name="leaving the call")

    async def start(self) -> None:
        """Carry out :meth:`Session.start`, after any other start or stop."""
        session = self._session
        current_task = asyncio.current_task()
        async with self._start_lock:
            self._start_task = current_task
            try:
                if session._stopping:
                    error = RuntimeError(
                        "Session cleanup is incomplete; call stop() again before starting"
                    )
                    if self.cleanup_error is not None:
                        raise error from self.cleanup_error
                    raise error
                await self._start_locked()
            finally:
                if self._start_task is current_task:
                    self._start_task = None

    async def _start_locked(self) -> None:
        """Start the session while the startup lock is held."""
        session = self._session
        if session._runtime_mode == "text_session":
            raise RuntimeError(
                "start() is not supported for text sessions. Use send_text() instead."
            )
        if session._closed:
            raise RuntimeError(
                "Session has been stopped and cannot be restarted. Create a new Session."
            )
        if session._is_running:
            return
        self._log_token = bind_session(session.session_id)
        transport_connected = False

        try:
            # Load models and open provider connections before the transport:
            # this can take seconds, and nothing reads the transport's audio until
            # ``start_ingress()`` below, so its queue would overflow meanwhile.
            await session._warmup.run(select=lambda name: name != "transport")
            self._raise_if_start_interrupted()

            # Before ``connect()``, which can already emit events they listen to.
            for helper in session.telephony.helpers:
                helper.start()

            await session.transport.connect()
            transport_connected = True
            self._raise_if_start_interrupted()

            # A transport's own warmup can need what ``connect()`` opened.
            await session._warmup.run(select=lambda name: name == "transport")
            self._raise_if_start_interrupted()

            session._is_running = True
            session._ended.clear()
            self._mark_active()
            session._audio_router.start_outbound()
            session._audio_router.start_ingress()
            session._runtime_scope.create_task(
                "pipeline_heartbeat",
                self._emit_heartbeats(),
            )
            session._greeting.on_session_started()
        except BaseException as startup_error:
            # Also when cancelled: the caller can drop its last reference to the
            # session as soon as start() raises.
            session._is_running = False
            self._mark_inactive()
            try:
                cleanup_error = await self._finish_interrupted_start(
                    transport_connected=transport_connected
                )
            finally:
                # Here, because the token belongs to this task's context.
                self._reset_session_log_context()
            if cleanup_error is not None:
                self.cleanup_error = cleanup_error
                session._stopping = True
                # A provider that did not close can keep the bus alive, and with
                # it this session. After a full rollback start() can be retried,
                # so the handlers stay.
                session._unsubscribe_session_event_handlers()
                raise startup_error from cleanup_error
            raise

    def _raise_if_start_interrupted(self) -> None:
        """Abort the start when ``stop(force=True)`` has run during an await.

        A provider can swallow the cancellation and return as if nothing happened.
        Going on would then bring a closed session back to life.
        """
        session = self._session
        if session._closed or session._stopping:
            raise asyncio.CancelledError("Session startup was interrupted by stop()")

    async def _finish_interrupted_start(
        self,
        *,
        transport_connected: bool,
    ) -> Exception | None:
        """Complete partial-start cleanup despite repeated caller cancellation."""
        session = self._session
        cleanup_task = asyncio.create_task(
            self._rollback_interrupted_start(transport_connected=transport_connected),
            name=f"easycat-start-rollback-{session.session_id}",
        )
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                # A second cancel must not strand what start() opened. The first
                # one is raised again once the cleanup is done.
                continue
            except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
                # Read below, so that the startup error stays the one raised.
                break
        try:
            cleanup_task.result()
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return exc
        except BaseException:  # noqa: BLE001 intentional boundary or best-effort cleanup
            return RuntimeError("Session startup rollback was interrupted")
        return None

    async def _rollback_interrupted_start(self, *, transport_connected: bool) -> None:
        """Release resources opened by a failed or cancelled start attempt."""
        session = self._session
        await session._audio_router.stop_ingress()
        await session._audio_router.stop_outbound()
        await session._runtime_scope.cancel_and_drain("pipeline_heartbeat")

        self._stop_helpers()
        session._cancellation.reset_turn_state()
        await self._leave_call()

        transport_error: Exception | None = None
        if transport_connected:
            try:
                await session.transport.disconnect()
            except Exception as exc:  # noqa: BLE001 aggregate independent rollback failures
                transport_error = exc

        try:
            await rollback_warmup_if_supported(session.agent)
        except Exception as agent_error:
            if transport_error is not None:
                raise ExceptionGroup(
                    "Session startup rollback failed",
                    [transport_error, agent_error],
                ) from None
            raise

        if transport_error is not None:
            raise transport_error

    async def stop(self, *, force: bool = False) -> None:
        """Carry out :meth:`Session.stop`. The order of the steps matters."""
        session = self._session
        current_task = asyncio.current_task()
        if current_task is None:  # pragma: no cover - asyncio always supplies one
            raise RuntimeError("Session.stop() requires a running asyncio task")
        if self._start_task is current_task:
            raise RuntimeError("Session.stop() cannot run reentrantly during start()")
        if current_task.cancelling():
            # Deliver a pending cancellation now. The count of cancellations below
            # tells the caller's own from that of a stop it has joined.
            await asyncio.sleep(0)

        # Wait for a start in progress, but do not hold its lock during the stop:
        # a force caller must still be able to take over from a graceful one.
        if force:
            # Before the cancel, so that the next start() to get the lock refuses.
            session._stopping = True
            session._turn_manager.close_admission()
            start_task = self._start_task
            if start_task is not None and not start_task.done():
                start_task.cancel()
            try:
                await asyncio.wait_for(
                    self._start_lock.acquire(),
                    timeout=SESSION_FORCE_START_LOCK_TIMEOUT_S,
                )
            except TimeoutError:
                # The start rolls itself back if it ever notices the cancellation.
                logger.warning("Session.start() ignored cancellation; continuing force teardown")
            else:
                self._start_lock.release()
        else:
            async with self._start_lock:
                session._stopping = True
                session._turn_manager.close_admission()

        # A second caller waits for the stop in progress. A force caller takes over
        # from a graceful one instead: it becomes the owner first and cancels the old
        # one then, so that a third caller joins it and does not race it.
        superseded_task: asyncio.Task[Any] | None = None
        while True:
            active_stop = self._stop_task
            if active_stop is None or active_stop.done():
                self._stop_task = current_task
                self._stop_force = force
                session._stopping = True
                self._reply_waits_for_stop = False
                break
            if active_stop is current_task:
                return
            if force and not self._stop_force:
                superseded_task = active_stop
                self._stop_task = current_task
                self._stop_force = True
                superseded_task.cancel()
                break
            if self._reply_runs_in(session._tts_scheduler.enclosing_turn_tasks()):
                self._reply_waits_for_stop = True
            cancellation_requests = current_task.cancelling()
            try:
                await asyncio.shield(active_stop)
            except asyncio.CancelledError:
                if current_task.cancelling() > cancellation_requests:
                    raise
                # Another force caller took over from the stop we joined. Join that.
                continue
            return

        if force:
            session._is_running = False

        stop_error: Exception | None = None
        try:
            if superseded_task is not None:
                done, _ = await asyncio.wait(
                    {superseded_task},
                    timeout=SESSION_SUPERSEDED_STOP_TIMEOUT_S,
                )
                if done:
                    try:
                        superseded_task.result()
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                        pass
                else:
                    logger.warning(
                        "Graceful Session.stop() ignored cancellation; continuing force teardown"
                    )

            if session._closed:
                # Finish cleanup that an earlier stop() could not.
                await session._stt_committer.retry_transferred_provider_close()
                self._finalize_debug_backends()
                return

            # A caller inside a turn (a bot-speaking handler, the agent's own code)
            # runs in tasks that wait for it. Waiting for those, or cancelling them,
            # would deadlock, so they are left out like ``current_task``.
            enclosing_tasks = session._tts_scheduler.enclosing_turn_tasks()
            prompt_task = session._application_turns.active_application_prompt
            prompt_is_current = prompt_task is not None and prompt_task in enclosing_tasks
            if not force:
                # Still running meanwhile: the outbound loop would otherwise exit the
                # first time its queue ran dry, mid-sentence.
                try:
                    await self._finish_spoken_turn(enclosing_tasks)
                    await self._finish_application_prompt(enclosing_tasks)
                finally:
                    session._is_running = False

            turn = session._turn
            if turn and not prompt_is_current:
                turn.cancel_token.cancel()

            # A text turn must not emit events once the session is torn down.
            text_token = session._application_turns.text_turn_cancel_token
            if text_token:
                text_token.cancel()
            text_task = session._application_turns.active_text_turn
            if text_task is not None and text_task is not current_task and not text_task.done():
                text_task.cancel()
                try:
                    await text_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                    pass
            if force and not prompt_is_current:
                await session._application_turns.cancel_application_prompt()

            # A reply started early belongs to no turn yet, and it uses the agent.
            await session._preemptive.cancel()

            stt_provider_close_transferred = False
            if force:
                # Cancel everything first and wait for it after that, so that no
                # task holds up the cancellation of the next.
                tasks: list[asyncio.Task[Any]] = []
                pipeline_task = session._audio_router.pipeline_task
                if (
                    pipeline_task
                    and pipeline_task is not current_task
                    and not pipeline_task.done()
                ):
                    pipeline_task.cancel()
                    tasks.append(pipeline_task)
                current_tts_task = session._tts_scheduler.active_turn_task
                if (
                    current_tts_task
                    and current_tts_task not in enclosing_tasks
                    and not current_tts_task.done()
                ):
                    current_tts_task.cancel()
                    tasks.append(current_tts_task)
                outbound_task = session._audio_router.outbound_task
                if (
                    outbound_task
                    and outbound_task is not current_task
                    and not outbound_task.done()
                ):
                    outbound_task.cancel()
                    tasks.append(outbound_task)

                runtime_signals = tuple(
                    session._runtime_scope.signal_cohort(
                        cohort,
                        force=True,
                        _exclude_tasks=enclosing_tasks or None,
                    )
                    for cohort in session._runtime_scope.cohorts(force=True)
                )
                for task in tasks:
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001, S110 intentional boundary or best-effort cleanup
                        pass
                stt_cleanup_complete = await session._stt_committer.cancel(turn)
                # The heartbeat, the greeting, the audio loops and the STT commits
                # can outlive the tasks above, and they use the providers.
                await self._drain_force_runtime_signals(runtime_signals, deferred=False)
                if stt_cleanup_complete is False:
                    # After the drain above, which cancels unfinished work one last
                    # time: that must not land inside ``provider.close()``. Work that
                    # finished during it needs no transfer, and STT closes below.
                    stt_provider_close_transferred = (
                        session._stt_committer.transfer_provider_close_to_owned_work()
                    )
                session._stt_committer.clear_task_handles()
                session._greeting.clear_task()
            else:
                pipeline_task = session._audio_router.pipeline_task
                if (
                    pipeline_task
                    and pipeline_task is not current_task
                    and not pipeline_task.done()
                ):
                    pipeline_task.cancel()
                    try:
                        await pipeline_task
                    except asyncio.CancelledError:
                        logger.debug("Audio pipeline task was cancelled")

                # A barge-in cleans up in a task of its own, which still needs the
                # providers, the transport and the journal.
                await session._runtime_scope.drain(BARGE_IN_CLEANUP_TASK)
                await session._greeting.cancel()
                if (await session._stt_committer.cancel(turn)) is False:
                    raise RuntimeError(
                        "STT provider cleanup remains lifecycle-owned; "
                        "retry stop() after it settles or use stop(force=True)"
                    )
                await session._tts_scheduler.cancel()

            await session._audio_router.stop_ingress()
            if not force:
                await session._runtime_scope.drain_cohort(
                    SUPERVISOR_STREAM_COHORT,
                    force=False,
                )
            self._stop_helpers()
            if session._config.outbound_queue is None:
                session._outbound_queue.close()
            # Before the disconnect, where it could hang in ``send_audio()``.
            await session._audio_router.stop_outbound(force=force)
            await session._runtime_scope.cancel_and_drain("pipeline_heartbeat")
            await self._leave_call()
            await session.transport.disconnect()
            await session._turn_manager.shutdown()
            runtime_close_error: Exception | None = None
            await session._release_replaced_agents()
            try:
                await aclose_if_supported(session.agent)
            except Exception as exc:
                runtime_close_error = exc
                logger.warning("Error closing agent during stop", exc_info=True)
            try:
                await session._action_runner.close_executors()
            except Exception as exc:
                if runtime_close_error is not None:
                    runtime_close_error = ExceptionGroup(
                        "Session runtime resource cleanup failed",
                        [runtime_close_error, exc],
                    )
                else:
                    runtime_close_error = exc
                logger.warning(
                    "Error closing action executors during stop",
                    exc_info=True,
                )
            try:
                await self._close_audio_providers(skip_stt=stt_provider_close_transferred)
            except Exception as provider_close_error:
                if runtime_close_error is not None:
                    raise runtime_close_error from provider_close_error
                raise
            if runtime_close_error is not None:
                raise runtime_close_error
            if force:
                await self._drain_force_runtime_signals(runtime_signals, deferred=True)
            session._turn_lifecycle.clear_identity()
            self._finalize_debug_backends()
            session._closed = True
            # The process-wide crash exporter holds on to this session until now.
            unregister = getattr(session, "_emergency_export_unregister", None)
            if unregister is not None:
                unregister()
        except BaseException as exc:
            stop_error = (
                exc
                if isinstance(exc, Exception)
                else RuntimeError("Session stop was interrupted by cancellation")
            )
            raise
        finally:
            owns_stop = self._stop_task is current_task
            if owns_stop:
                # Also after a failed stop, which must not keep the session alive or
                # changing. A stop that was taken over leaves this to the new owner.
                session._unsubscribe_session_event_handlers()
                self._stop_task = None
                self._stop_force = False
                # Also after a failed stop, so that whoever waits for the end
                # can retry it instead of waiting for ever.
                session._ended.set()
                if session._closed:
                    self.cleanup_error = None
                    session._stopping = False
                else:
                    self.cleanup_error = stop_error or RuntimeError(
                        "Session stop did not complete"
                    )
                    # No start() until another stop() has finished this one.
                    session._stopping = True
                self._mark_inactive()
                self._reset_session_log_context()
                session._record_debug_bundle()

    async def _finish_spoken_turn(self, enclosing_tasks: set[asyncio.Task[Any]]) -> None:
        """Let the reply in progress reach the caller before a graceful stop.

        Covers a voice turn from the moment the caller finished talking until
        they have heard the reply. The wait is bounded, and ends once the caller
        has left, since there is then nobody to hear it. New turns are already
        refused, so the caller cannot interrupt this last reply: nothing would
        answer them.
        """
        session = self._session
        turn_task = session._tts_scheduler.active_turn_task
        if (
            turn_task is None
            or self._reply_runs_in(enclosing_tasks)
            or not session._is_running
            or session._audio_router.pipeline_task is None
            or session._turn_manager.state
            not in (TurnManagerState.PROCESSING, TurnManagerState.BOT_SPEAKING)
        ):
            return
        session._audio_router.ignore_input()
        finished = await self._wait_for_reply(
            turn_task,
            timeout=SESSION_GRACEFUL_SPOKEN_TURN_TIMEOUT_S,
            still_wanted=lambda: not session._audio_router.listener_has_left,
        )
        if not finished:
            logger.warning(
                "Graceful Session.stop() waited %.1fs for the reply in progress; cancelling it",
                SESSION_GRACEFUL_SPOKEN_TURN_TIMEOUT_S,
            )

    async def _finish_application_prompt(self, enclosing_tasks: set[asyncio.Task[Any]]) -> None:
        """Let a running ``prompt_agent()`` finish before a graceful stop.

        A prompt finishes even after the caller has left; only its playback is then
        skipped. The wait is bounded, and so is the cancellation after it, so that a
        prompt which ignores cancellation cannot hang the stop.
        """
        session = self._session
        prompt_task = session._application_turns.active_application_prompt
        if prompt_task is None or self._reply_runs_in(enclosing_tasks):
            return
        if not await self._wait_for_reply(prompt_task, timeout=SESSION_GRACEFUL_PROMPT_TIMEOUT_S):
            logger.warning(
                "Graceful Session.stop() prompt wait exceeded %.1fs; "
                "cancelling the application prompt before teardown",
                SESSION_GRACEFUL_PROMPT_TIMEOUT_S,
            )
            await session._application_turns.cancel_application_prompt()

    def _reply_runs_in(self, tasks: set[asyncio.Task[Any]]) -> bool:
        """Whether one of ``tasks`` has to go on before the reply can finish."""
        session = self._session
        return not tasks.isdisjoint(
            {
                session._tts_scheduler.active_turn_task,
                session._application_turns.active_application_prompt,
                session._audio_router.outbound_task,
            }
        )

    async def _wait_for_reply(
        self,
        task: asyncio.Task[Any],
        *,
        timeout: float,
        still_wanted: Callable[[], bool] = lambda: True,
    ) -> bool:
        """Wait for the task that speaks a reply; return ``False`` on timeout.

        Gives up as soon as the reply itself calls ``stop()``, as ``end_call``
        does: it then waits for this stop, and this stop must not wait for it.
        """
        deadline = time.monotonic() + timeout
        while not task.done() and still_wanted() and not self._reply_waits_for_stop:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.wait({task}, timeout=min(remaining, _REPLY_POLL_S))
        return True

    def _reset_session_log_context(self) -> None:
        """Restore this task's pre-session logging correlation binding."""
        token = self._log_token
        if token is None:
            return
        self._log_token = None
        reset_session(token)

    def _finalize_debug_backends(self) -> None:
        """Close the journal and the artifact store, and keep a read-only view.

        ``session.journal.read()`` and ``export_debug_bundle()`` work after the stop.
        """
        session = self._session
        state = session._debug_backends.destroy()
        session._journal = state.journal
        session._artifact_store = state.artifact_store

    def _stop_helpers(self) -> None:
        """Stop attached helper components that own event subscriptions/state."""
        session = self._session
        for helper in session.telephony.helpers:
            try:
                helper.stop()
            except Exception:
                logger.debug("Error stopping session helper", exc_info=True)

    async def _leave_call(self) -> None:
        """End a phone call that would stay open without this session."""
        session = self._session
        for part in (*session.telephony.helpers, *session._action_runner.executors):
            leave_call = getattr(part, "leave_call", None)
            if leave_call is None:
                continue
            # A task of its own goes on when this one is cancelled or runs out of time.
            leaving = self._leaving_call.create_task(
                f"end the phone call ({type(part).__name__})", leave_call(session), replace=True
            )
            done, _ = await asyncio.wait({leaving}, timeout=SESSION_LEAVE_CALL_TIMEOUT_S)
            if not done:
                logger.error("The phone provider does not answer, so the call may still be open")

    async def _close_audio_providers(self, *, skip_stt: bool = False) -> None:
        """Release optional resources owned by audio providers."""
        session = self._session
        providers = (
            ("stt", session.stt),
            ("tts", session.tts),
            ("vad", session.vad),
            ("noise_reducer", session.noise_reducer),
            ("echo_canceller", session.echo_canceller),
        )
        closed: set[int] = set()
        deferred = {id(session.stt)} if skip_stt else set()
        close_errors: list[Exception] = []
        for name, provider in providers:
            provider_id = id(provider)
            if provider_id in closed or provider_id in deferred:
                continue
            closed.add(provider_id)
            try:
                await close_if_supported(provider)
            except Exception as exc:
                close_errors.append(exc)
                logger.warning("Error closing %s provider", name, exc_info=True)
        if close_errors:
            primary = close_errors[0]
            if len(close_errors) > 1:
                raise primary from close_errors[1]
            raise primary

    async def _drain_force_runtime_signals(
        self,
        signals: tuple[RuntimeCohortSignal, ...],
        *,
        deferred: bool,
    ) -> None:
        """Drain force-signalled work in its owner-safe teardown phase."""
        session = self._session
        current = asyncio.current_task()
        for signal in signals:
            requires_owner_close = signal.includes_action(RuntimeTaskAction.FINISH)
            if requires_owner_close is not deferred:
                continue
            try:
                await session._runtime_scope.drain_cohort(signal)
            except asyncio.CancelledError:
                if current is not None and current.cancelling():
                    raise
            except Exception:  # noqa: BLE001, S110 a forced stop closes the rest all the same
                pass

    async def _emit_heartbeats(self, interval_s: float = 1.0) -> None:
        """Journal a ``pipeline_heartbeat`` record at a steady interval.

        ``loop_lag_ms`` is how late each one woke up. Hundreds of milliseconds mean
        that a synchronous handler blocks the event loop, and the audio with it.
        """
        session = self._session
        loop = asyncio.get_running_loop()
        next_deadline = loop.time() + interval_s
        try:
            while session._is_running:
                await asyncio.sleep(max(0.0, next_deadline - loop.time()))
                now = loop.time()
                loop_lag_ms = max(0.0, (now - next_deadline) * 1000.0)
                session._journal_sink.append_record(
                    name="pipeline_heartbeat",
                    data={
                        "interval_ms": int(interval_s * 1000),
                        "loop_lag_ms": round(loop_lag_ms, 3),
                        "outbound_queue_len": session._outbound_queue.qsize(),
                        "outbound_queue_drops": session._outbound_queue.drops,
                    },
                )
                telemetry.record_histogram(
                    "easycat.event_loop.lag",
                    loop_lag_ms / 1000.0,
                    {"easycat.stage": "session"},
                )
                telemetry.observe_gauge(
                    "easycat.queue.depth",
                    session._outbound_queue.qsize(),
                    {"easycat.stage": "audio_queue"},
                )
                telemetry.observe_gauge(
                    "easycat.journal.degraded",
                    1 if session._journal is not None and session._journal.degraded else 0,
                )
                next_deadline = now + interval_s
        except asyncio.CancelledError:
            pass

    def _mark_active(self) -> None:
        if self._observability_active:
            return
        telemetry.session_started()
        self._observability_active = True

    def _mark_inactive(self) -> None:
        if not self._observability_active:
            return
        telemetry.session_ended()
        self._observability_active = False

    @contextmanager
    def active_for_one_call(self) -> Iterator[None]:
        """Count the session as active during a call that needs no ``start()``."""
        was_active = self._observability_active
        self._mark_active()
        try:
            with telemetry.span("easycat.session", {"easycat.surface": "agent_bridge"}):
                yield
        finally:
            if not was_active:
                self._mark_inactive()

    def input_ended(self) -> None:
        """React to the end of the caller's audio: they have left.

        A ``stop()`` in progress announces the end itself, when it is done.
        """
        self._session._is_running = False
        if self._stop_task is None:
            self._session._ended.set()
