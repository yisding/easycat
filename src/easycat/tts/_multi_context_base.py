"""Multi-context synthesis shared by the Cartesia and ElevenLabs TTS."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from easycat.audio_format import PCM16_MONO_24K, AudioFormat
from easycat.events import TTSEvent
from easycat.reconnecting_ws import ReconnectingWebSocket
from easycat.tts._multi_context_ws import MultiContextAdapter, MultiContextWSManager, _Context
from easycat.tts._ws_base import _WSTTSBase
from easycat.tts.base import _AudioConversionState
from easycat.tts.input import TTSInput, coerce_tts_input

logger = logging.getLogger(__name__)


class _MultiContextTTSBase(_WSTTSBase):
    """A WebSocket TTS provider that keeps one socket open across turns.

    Each utterance runs in its own context on the shared socket. Subclasses
    describe their wire format through the hooks below.
    """

    # Response key that names the context a frame belongs to.
    _context_key: str = "context_id"

    def __init__(self, output_format: AudioFormat = PCM16_MONO_24K) -> None:
        super().__init__(output_format=output_format)
        self._persistent_audio_states: dict[str, _AudioConversionState] = {}

    # ── Wire-format hooks ─────────────────────────────────────────

    def _build_multi_ws(
        self,
        on_reconnect: Callable[[], Awaitable[None]],
    ) -> ReconnectingWebSocket:
        """Build the shared socket with the manager's reconnect hook.

        The manager replays every live context on reconnect.
        """
        raise NotImplementedError

    def _context_request_frames(self, text: str, context_id: str) -> list[str]:
        """Frames that synthesize *text* in one context."""
        raise NotImplementedError

    def _context_cancel_frames(self, context_id: str) -> list[str]:
        """Frames that end one context without closing the socket."""
        raise NotImplementedError

    def _socket_close_frames(self) -> list[str]:
        """Frames that close the shared socket gracefully."""
        return []

    def _on_global_frame(self, parsed: Any) -> None:
        """Handle a parsed frame that names no context."""
        raise NotImplementedError

    def _decode_message(
        self,
        msg: dict[str, Any],
        *,
        state: _AudioConversionState | None = None,
    ) -> tuple[list[TTSEvent], bool]:
        """Decode one parsed message into ``(events, is_terminal)``."""
        raise NotImplementedError

    def _report_synthesis_failure(self, exc: Exception) -> None:
        """Log *exc* and emit it as a provider error."""
        raise NotImplementedError

    async def _release_context(
        self,
        mgr: MultiContextWSManager,
        ctx: _Context,
        *,
        terminal_received: bool,
    ) -> None:
        """Unregister a finished context, or cancel an abandoned one remotely."""
        raise NotImplementedError

    # ── Shared machinery ──────────────────────────────────────────

    def _route_key(self, parsed: Any) -> str | None:
        return parsed.get(self._context_key) if isinstance(parsed, dict) else None

    def _get_mgr(self) -> MultiContextWSManager:
        """Build the multi-context manager on first use."""
        if self._mgr is None:
            adapter = MultiContextAdapter(
                connect_factory=lambda on_reconnect: self._build_multi_ws(on_reconnect),
                parse_frame=self._parse_frame,
                route_key=self._route_key,
                context_cancel_frames=self._context_cancel_frames,
                on_context_replay=self._reset_persistent_audio_alignment,
                socket_close_frames=self._socket_close_frames,
                on_global_frame=self._on_global_frame,
                context_queue_maxsize=self._config.context_queue_maxsize,
            )
            self._mgr = self._make_multi_context_manager(adapter)
        return self._mgr

    def _reset_persistent_audio_alignment(self, context_id: str) -> None:
        state = self._persistent_audio_states.get(context_id)
        if state is not None:
            self._reset_audio_alignment(state=state)

    def _discard_persistent_audio_state(self, context_id: str) -> None:
        state = self._persistent_audio_states.pop(context_id, None)
        if state is not None:
            self._reset_audio_alignment(state=state)

    async def _cancel_live_contexts(self) -> None:
        """Cancel every live context and keep the shared socket open.

        Targeting the manager's live contexts, not a "current context" field
        the synthesize task's ``finally`` can null underneath us, avoids a
        cross-task race where the cancel frame is never sent. The manager falls
        back to a full socket close if the cancel send fails.
        """
        if self._mgr is not None:
            await self._mgr.cancel_all()

    async def warmup(self) -> None:
        """Best-effort connect the shared socket before the first reply."""
        try:
            await asyncio.wait_for(
                self._get_mgr().connect(),
                timeout=self._config.warmup_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            # Startup warmup is an optimization, not a new availability gate.
            # The manager clears a failed socket so synthesize() can retry.
            logger.debug("%s TTS warmup skipped: %s", self._provider_log_label, exc)

    async def stop(self) -> None:
        """Stop the live utterances and keep the shared socket open."""
        await super().stop()
        await self._cancel_live_contexts()

    async def cancel(self) -> None:
        """Cancel the live utterances and keep the shared socket open."""
        # Mark cancelled BEFORE sending the cancel frames so the receive loop
        # treats any in-flight chunk as discarded.
        await super().cancel()
        await self._cancel_live_contexts()

    async def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        """Synthesize one utterance in its own context on the shared socket."""
        # The default input policy makes the scheduler deliver plain text here.
        text = coerce_tts_input(payload).text
        self._start_synthesis()
        mgr = self._get_mgr()
        # open_context() performs the initial connect when the socket is cold,
        # so it lives INSIDE the guarded block: a failed first connect must
        # still emit the provider error and run _end_synthesis() (clearing
        # is_active).
        ctx: _Context | None = None
        terminal_received = False
        try:
            ctx = await mgr.open_context()
            audio_state = self._new_audio_conversion_state()
            self._persistent_audio_states[ctx.context_id] = audio_state
            await mgr.send(ctx, self._context_request_frames(text, ctx.context_id))

            async for msg in ctx.frames():
                if self._cancelled:
                    break
                # Mandatory recv-side guard: drop a stray late frame from a
                # prior or cancelled context.
                if not isinstance(msg, dict) or msg.get(self._context_key) not in (
                    None,
                    ctx.context_id,
                ):
                    continue
                events, terminal = self._decode_message(msg, state=audio_state)
                for event in events:
                    yield event
                if terminal:
                    terminal_received = True
                    break
            # Cancellation is context-scoped on the persistent socket. A
            # successor context can reset the provider-global cancellation
            # flag before this generator unwinds, so use the manager-owned
            # context state when deciding whether delayed resampler output is
            # still deliverable.
            tail = self._finish_audio_event(emit=not ctx.cancelled, state=audio_state)
            if tail is not None:
                yield tail

        except Exception as exc:
            if not self._cancelled:
                self._report_synthesis_failure(exc)
                raise
        finally:
            if ctx is not None:
                try:
                    await self._release_context(mgr, ctx, terminal_received=terminal_received)
                finally:
                    self._discard_persistent_audio_state(ctx.context_id)
            self._end_synthesis()
