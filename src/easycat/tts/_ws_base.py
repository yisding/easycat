"""Shared WebSocket lifecycle helpers for streaming TTS providers.

The Cartesia, Deepgram, and ElevenLabs WebSocket TTS providers all repeat the
same mechanism: a ``ReconnectingWebSocket`` held in ``self._ws`` and an
idempotent ``_close_ws``. This base holds *only* that WebSocket mechanism; the
fire-and-forget ``Error``-emit path (shared with the STT WebSocket base and the
OpenAI HTTP TTS provider) lives on
:class:`~easycat._provider_helpers.ProviderErrorEmitter`.
"""

from __future__ import annotations

import logging
from typing import Any

from easycat._json import decode_json_object
from easycat._provider_helpers import ProviderErrorEmitter
from easycat.audio_format import PCM16_MONO_24K, AudioFormat
from easycat.events import ErrorStage
from easycat.reconnecting_ws import ReconnectingWebSocket
from easycat.runtime.scope import RuntimeScope, RuntimeScopeState
from easycat.tts._multi_context_ws import MultiContextAdapter, MultiContextWSManager
from easycat.tts.base import TTSBase

logger = logging.getLogger(__name__)


class _WSTTSBase(ProviderErrorEmitter, TTSBase):
    """Base class for TTS providers backed by a streaming WebSocket.

    Subclasses must set :attr:`_provider_error_name` (the ``provider`` string
    attached to emitted :class:`~easycat.events.Error` events) and
    :attr:`_provider_log_label` (the human-readable name used in log lines),
    expose their config on ``self._config`` (with an ``event_bus`` attribute),
    and assign the active socket to ``self._ws``.

    The fire-and-forget ``Error``-emit path (with strong task references so the
    loop does not GC them mid-emit) and ``_drain_emit_tasks`` are inherited from
    :class:`~easycat._provider_helpers.ProviderErrorEmitter`. Each provider
    still owns its frame builders, URL/auth, and the provider-specific context
    keys it passes to :meth:`_emit_provider_error` (``http_status`` / ``body``
    / ``ws_close_code`` / ``status_code``), since those are legitimately
    per-provider.
    """

    _error_stage = ErrorStage.TTS
    # Human-readable label used in log lines (e.g. ``"Cartesia"``).
    _provider_log_label: str = "TTS"
    # Provider config, set by subclasses (see class docstring).
    _config: Any

    def __init__(self, output_format: AudioFormat = PCM16_MONO_24K) -> None:
        super().__init__(output_format=output_format)
        self._ws: ReconnectingWebSocket | None = None
        # Multi-context socket manager, built lazily by the Cartesia and
        # ElevenLabs providers. Deepgram owns its socket directly in ``_ws``.
        self._mgr: MultiContextWSManager | None = None
        self._runtime_scope: RuntimeScope | None = None
        self._owns_runtime_scope = False
        self._init_emit_tasks()

    def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach persistent WebSocket work to an application lifecycle."""
        if not name:
            raise ValueError("TTS RuntimeScope name must be non-empty")
        current = self._runtime_scope
        if current is not None:
            if current.parent is parent:
                return
            if not self._owns_runtime_scope or (self._mgr is None and current.tasks()):
                raise RuntimeError("Cannot reattach TTS runtime work after manager creation")
        attached = parent.create_child(name)
        if self._mgr is not None:
            assert current is not None
            self._mgr.rehome_runtime_scope(current, attached)
        self._runtime_scope = attached
        self._owns_runtime_scope = False

    def _ensure_runtime_scope(self) -> RuntimeScope:
        scope = self._runtime_scope
        if scope is None:
            scope = RuntimeScope(name="tts-provider-runtime")
            self._runtime_scope = scope
            self._owns_runtime_scope = True
        return scope

    def _make_multi_context_manager(
        self,
        adapter: MultiContextAdapter,
    ) -> MultiContextWSManager:
        """Build a manager beneath this provider's lifecycle scope."""
        return MultiContextWSManager(adapter, runtime_scope=self._ensure_runtime_scope())

    @staticmethod
    def _parse_frame(frame: Any) -> dict[str, Any] | None:
        """Parse a raw wire frame to a dict once (None for non-text/non-object)."""
        return decode_json_object(frame)

    async def _close_ws(self) -> None:
        """Close the current WebSocket connection (idempotent)."""
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.close()
        except Exception:
            # Keep the exact wrapper reachable so stop()/close() can retry a
            # fail-once provider close instead of reporting false success.
            logger.debug("Error closing %s WebSocket", self._provider_log_label, exc_info=True)
            raise
        else:
            if self._ws is ws:
                self._ws = None

    async def close(self) -> None:
        """Close the WebSocket and drain in-flight Error-emit tasks.

        Shared teardown for every WebSocket TTS provider. The fire-and-forget
        ``_emit_provider_error`` tasks are awaited rather than left dangling
        into interpreter shutdown. A multi-context manager owns its socket, so
        ``_close_ws`` is then a no-op.
        """
        try:
            if self._mgr is not None:
                await self._mgr.aclose()
            await self._close_ws()
        finally:
            try:
                await self._drain_emit_tasks()
            finally:
                await self._close_owned_runtime_scope_if_idle()

    async def _close_owned_runtime_scope_if_idle(self) -> None:
        scope = self._runtime_scope
        manager = self._mgr
        if (
            not self._owns_runtime_scope
            or scope is None
            or scope.state is not RuntimeScopeState.OPEN
            or not scope.empty
            or (manager is not None and not manager.runtime_cleanup_complete)
        ):
            return
        await scope.close()
        if self._runtime_scope is scope:
            self._runtime_scope = None
            self._owns_runtime_scope = False
