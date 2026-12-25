"""Shared WebSocket lifecycle for the streaming TTS providers.

Each provider keeps one socket open for the whole voice session. Deepgram plays
one utterance at a time and holds its socket in ``self._ws``. Cartesia and
ElevenLabs share a socket between utterances through ``self._mgr`` (see
:mod:`easycat.tts._multi_context_base`). This base closes whichever one is in
use and ties its background work to the session.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, Self

from easycat._internal.json import decode_json_object
from easycat._internal.numeric import require_positive_int, require_positive_number
from easycat._internal.provider_errors import ProviderErrorEmitter
from easycat._internal.task_scope import RuntimeScope, RuntimeScopeState
from easycat.audio.format import PCM16_MONO_24K, AudioFormat
from easycat.events import ErrorStage
from easycat.reconnecting_ws import (
    ReconnectCallback,
    ReconnectConfig,
    ReconnectingWebSocket,
    close_code,
)
from easycat.tts._multi_context_ws import MultiContextAdapter, MultiContextWSManager
from easycat.tts.base import TTSBase

logger = logging.getLogger(__name__)


@dataclass(kw_only=True)
class WebSocketTTSConfig:
    """The settings that all WebSocket text-to-speech providers share."""

    # The rates to choose from when the session picks one for its transport.
    _wire_rates: ClassVar[tuple[int, ...]] = (8000, 16000, 24000)

    sample_rate: int = 24000
    output_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_24K)
    # The session puts its own bus here, so that failures reach the journal.
    event_bus: object | None = None
    # A lost connection is opened again this many times, and -1 means without a limit.
    reconnect_max_retries: int = 3
    reconnect_base_delay: float = 1.0
    reconnect_max_delay: float = 30.0
    # The start of a session waits at most this long for the connection. When it is over,
    # the first utterance connects with the retries above.
    warmup_timeout_s: float = 5.0

    def __post_init__(self) -> None:
        name = type(self).__name__
        require_positive_int(f"{name}.sample_rate", self.sample_rate)
        require_positive_number(f"{name}.warmup_timeout_s", self.warmup_timeout_s)

    def with_output_format(self, target: AudioFormat) -> Self:
        """Return a config that emits *target*, unless a rate or format was chosen before."""
        if (self.sample_rate, self.output_format) != (24000, PCM16_MONO_24K):
            return self
        enough = [rate for rate in self._wire_rates if rate >= target.sample_rate]
        rate = min(enough, default=max(self._wire_rates))
        return replace(self, sample_rate=rate, output_format=target)


class _WSTTSBase(ProviderErrorEmitter, TTSBase):
    """Base class for TTS providers with a streaming WebSocket.

    A subclass opens its socket with :meth:`_make_ws`, and keeps it in ``self._ws`` or
    behind ``self._mgr``.
    """

    _error_stage = ErrorStage.TTS
    # Human-readable name for log lines and error texts.
    _provider_log_label: str = "TTS"

    def __init__(self, config: Any) -> None:
        super().__init__(output_format=config.output_format)
        self._config = config
        self._source_format = AudioFormat(
            sample_rate=config.sample_rate, channels=1, sample_width=2
        )
        # At most one of these is set, on first use.
        self._ws: ReconnectingWebSocket | None = None
        self._mgr: MultiContextWSManager | None = None
        self._runtime_scope: RuntimeScope | None = None
        self._owns_runtime_scope = False
        self._init_emit_tasks()

    def _make_ws(
        self,
        url: str,
        headers: dict[str, str],
        on_reconnect: ReconnectCallback,
    ) -> ReconnectingWebSocket:
        config = self._config
        return ReconnectingWebSocket(
            url=url,
            config=ReconnectConfig(
                extra_headers=headers,
                max_retries=config.reconnect_max_retries,
                base_delay=config.reconnect_base_delay,
                max_delay=config.reconnect_max_delay,
            ),
            event_bus=self._resolve_event_bus(),
            provider_name=f"{self._provider_error_name}_tts",
            on_reconnect=on_reconnect,
        )

    def _report_failure(self, exc: Exception) -> None:
        """Log and emit an exception that ended an utterance."""
        logger.error("%s TTS failed: %s", self._provider_log_label, exc)
        # The close code tells why the server hung up, such as 1008 for a refused model.
        self._emit_provider_error(exc, ws_close_code=close_code(exc))

    def _report_server_error(self, message: object, **context: Any) -> None:
        """Emit an error that the server sent as a message."""
        text = f"{self._provider_log_label} TTS error: {message or 'unknown error'}"
        self._emit_provider_error(RuntimeError(text), **context)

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
