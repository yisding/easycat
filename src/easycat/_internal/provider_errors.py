"""Reports provider failures as ``Error`` events without losing the task that sends them."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from easycat._internal.event_tasks import RuntimeEventTaskScope
from easycat._internal.task_scope import RuntimeScope

if TYPE_CHECKING:
    from easycat.events import ErrorStage

logger = logging.getLogger(__name__)

_PROVIDER_EVENT_TASK_NAME = "provider_error_emit"
_PROVIDER_EVENT_COHORT = "provider-events"


class ProviderErrorEmitter:
    """Mixin that posts journal-visible ``Error`` events for provider failures.

    The STT and TTS WebSocket bases (and the HTTP STT/TTS providers) all need
    the same subtle async lifecycle: resolve an event bus, attach context as
    notes on the exception, fire a ``bus.emit(Error(...))`` task, and keep a
    *strong* reference to that task so the event loop (which only holds a weak
    one) cannot garbage-collect it mid-emit. This mixin owns that one copy.

    Subclasses configure two things:

    - ``_error_stage`` — the :class:`~easycat.events.ErrorStage` the event is
      tagged with (``STT`` or ``TTS``).
    - ``_provider_error_name`` — the ``provider`` string attached to the event.

    The bus is the ``event_bus`` of ``self._config``, or else the one that the session
    hands over with :meth:`set_event_bus`. Without any this is a no-op (the surrounding
    stage still records a ``stage_error`` for any propagated exception).
    """

    # Subclasses set these. Defaults keep the mixin importable on its own.
    _error_stage: ErrorStage
    _provider_error_name: str = "unknown"
    _session_event_bus: Any | None = None

    def _init_emit_tasks(self) -> None:
        """Initialize the lazily attached provider-event scope.

        Session-owned providers attach this emitter beneath the Session root.
        A provider used standalone lazily creates and drains its own supervised
        lifecycle root instead.
        """
        label = self._provider_error_name or "unknown"
        self._event_tasks = RuntimeEventTaskScope(
            owner_label=f"{label}-provider",
            member_name=_PROVIDER_EVENT_TASK_NAME,
            cohort=_PROVIDER_EVENT_COHORT,
            logger=logger,
            failure_message="Provider Error event emission failed",
        )

    def _attach_provider_event_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach provider-event work to its owning application lifecycle."""
        self._event_tasks.attach(parent, name=name)

    def _ensure_emit_scope(self) -> RuntimeScope:
        return self._event_tasks.ensure_scope()

    def set_event_bus(self, event_bus: Any) -> None:
        """Report errors on *event_bus*, unless the config names another one.

        The config itself stays as it is, because its owner may share it between sessions.
        """
        self._session_event_bus = event_bus

    def _resolve_event_bus(self) -> Any | None:
        """Return the event bus to emit on, or ``None`` to skip emission."""
        configured = getattr(getattr(self, "_config", None), "event_bus", None)
        return configured if configured is not None else self._session_event_bus

    def _emit_provider_error(self, exc: BaseException, **context: Any) -> None:
        """Post a journal-visible ``Error`` event, with provider context.

        Context values are attached as notes on the exception so the existing
        ``Error`` event shape carries them without needing a new event type;
        ``None`` values are skipped.
        """
        bus = self._resolve_event_bus()
        if bus is None:
            return
        from easycat.events import Error, _add_exception_notes

        _add_exception_notes(exc, **context)
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # no running loop
            logger.debug("Could not emit provider error - no running loop", exc_info=True)
            return
        self._event_tasks.create_task(
            bus.emit(
                Error(
                    exception=exc,
                    stage=self._error_stage,
                    provider=self._provider_error_name,
                )
            ),
            task_name=f"{self._provider_error_name}:error-emit",
        )

    async def _drain_emit_tasks(self) -> None:
        """Await any in-flight fire-and-forget ``_emit_provider_error`` tasks.

        Keeps teardown from leaving emit tasks dangling into interpreter
        shutdown ("Task was destroyed but it is pending"). Late emits are
        already safe (the journal sink no-ops after Session finalization), so
        this is lifecycle tidiness, not correctness.
        """
        scope = self._event_tasks.scope
        if scope is None:
            return
        current = asyncio.current_task()
        if current in scope.tasks(_PROVIDER_EVENT_TASK_NAME):
            # An Error subscriber may initiate provider/session teardown from
            # inside the tracked emit task. Do not await sibling emit tasks
            # here either: another subscriber can be joining this same
            # teardown, which would otherwise create a cross-task cycle.
            return
        await scope.drain(_PROVIDER_EVENT_TASK_NAME, suppress_errors=True)
        await self._event_tasks.release_standalone_if_empty()

    async def _drain_provider_error_tasks(self) -> None:
        """Implement STTBase's explicit provider-error drain hook."""
        await self._drain_emit_tasks()
