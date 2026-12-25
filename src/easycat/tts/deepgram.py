"""Deepgram TTS (Aura) provider implementation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from easycat._internal.extras import make_version_info
from easycat._internal.numeric import require_positive_number
from easycat.events import TTSEvent
from easycat.reconnecting_ws import ReconnectingWebSocket
from easycat.tts._websocket_base import WebSocketTTSConfig, _WSTTSBase
from easycat.tts.input import TTSInput, coerce_tts_input

logger = logging.getLogger(__name__)

# Our own name for a warning of Deepgram: it ignored the Flush, and no more audio will come.
_FLUSH_RATE_LIMITED = "__flush_rate_limited__"


@dataclass
class DeepgramTTSConfig(WebSocketTTSConfig):
    """Settings for Deepgram's Aura voices. The model name is also the voice."""

    api_key: str = field(default="", repr=False)
    model: str = "aura-asteria-en"
    base_url: str = "wss://api.deepgram.com/v1/speak"
    # How long an interruption waits for Deepgram to confirm that the old speech is over.
    # After that the connection is closed, because old audio could still come in.
    clear_timeout_s: float = 1.0

    def __post_init__(self) -> None:
        super().__post_init__()
        require_positive_number("DeepgramTTSConfig.clear_timeout_s", self.clear_timeout_s)


class DeepgramTTS(_WSTTSBase):
    """Speaks with Deepgram's Aura WebSocket.

    One socket opens when the session starts and serves one utterance after the other. An
    interruption sends ``Clear``, and the socket stays open when Deepgram confirms it.
    """

    _provider_error_name = "deepgram"
    _provider_log_label = "Deepgram"
    _flush_limit = 20
    _flush_window_s = 60.0

    def __init__(self, config: DeepgramTTSConfig) -> None:
        super().__init__(config)
        self._stream_lock = asyncio.Lock()
        # Serializes every outbound control frame on the context-free persistent
        # socket. In particular, Clear must never overtake an admitted Speak.
        self._send_lock = asyncio.Lock()
        self._synthesis_owner: asyncio.Task[Any] | None = None
        self._cycle_done: asyncio.Event | None = None
        self._flush_times: deque[float] = deque()
        # What to send again after a reconnect. Set only while the utterance is on its way.
        self._pending_text: str | None = None

    def _build_url(self) -> str:
        """Build the Deepgram TTS WebSocket URL with query parameters."""
        return (
            f"{self._config.base_url}"
            f"?model={self._config.model}"
            "&encoding=linear16"
            f"&sample_rate={self._config.sample_rate}"
        )

    def _create_ws(self) -> ReconnectingWebSocket:
        headers = {"Authorization": f"Token {self._config.api_key}"}
        return self._make_ws(self._build_url(), headers, self._replay_request)

    async def _ensure_ws(self) -> ReconnectingWebSocket:
        """Return a live socket, connecting or reconnecting when necessary."""
        ws = self._ws
        if ws is None:
            self._flush_times.clear()
            ws = self._create_ws()
            self._ws = ws
            await ws.connect()
        elif not ws.is_connected:
            await ws.connect()
        return ws

    async def _ensure_flush_capacity(self) -> ReconnectingWebSocket:
        """Take a new socket before Deepgram's limit for ``Flush`` on the old one is reached."""
        now = time.monotonic()
        cutoff = now - self._flush_window_s
        while self._flush_times and self._flush_times[0] <= cutoff:
            self._flush_times.popleft()
        if len(self._flush_times) >= self._flush_limit:
            await self._close_ws()
        return await self._ensure_ws()

    def _record_flush(self) -> None:
        self._flush_times.append(time.monotonic())

    async def warmup(self) -> None:
        """Best-effort connect the persistent socket before the first reply."""
        async with self._stream_lock:
            try:
                await asyncio.wait_for(
                    self._ensure_ws(),
                    timeout=self._config.warmup_timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
                # Not an error: the first utterance connects again.
                logger.debug("Deepgram TTS warmup skipped: %s", exc)
                await self._close_ws()

    async def _replay_request(self) -> None:
        """Send the utterance again after a reconnect. It starts from the top.

        The caller hears some words twice, which is better than half a sentence.
        """
        ws = self._ws
        text = self._pending_text
        if ws is None or text is None or self._cancelled:
            return
        # The limit counts per connection.
        self._flush_times.clear()
        self._reset_audio_state()
        # Without the lock: the send that found the drop still holds it, and it waits for this
        # callback.
        await self._send_speak_and_flush_unlocked(ws, text)

    def _handle_control(self, message: str) -> str | None:
        """Report what a control message says, and return its type."""
        ctrl = self._parse_frame(message)
        if ctrl is None:
            return None
        ctrl_type = ctrl.get("type")
        if ctrl_type == "Error":
            self._report_error_message(ctrl)
        elif ctrl_type == "Warning":
            description = ctrl.get("description") or ctrl.get("message") or ctrl.get("reason")
            logger.info("Deepgram TTS warning: %s", description or ctrl)
            if isinstance(description, str) and "flush" in description.lower():
                return _FLUSH_RATE_LIMITED
        return str(ctrl_type) if ctrl_type is not None else None

    def _terminal_cycle_state(self, ctrl_type: str | None) -> bool | None:
        """Return None to go on reading. True ends the utterance, False also ends the socket."""
        if ctrl_type in {"Flushed", "Error"}:
            return True
        if ctrl_type == _FLUSH_RATE_LIMITED:
            self._emit_provider_error(
                RuntimeError("Deepgram TTS flush rate limit reached; rotating socket")
            )
            return False
        return None

    async def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        text = coerce_tts_input(payload).text
        # One utterance at a time: the messages do not say which one they belong to.
        async with self._stream_lock:  # noqa: SIM117 nested scopes clarify setup and cleanup
            # Who stops reading early closes this generator, and then the inner one cleans up.
            async with contextlib.aclosing(self._synthesize_locked(text)) as stream:
                async for event in stream:
                    yield event

    def _cancelled_cycle_finished(self, message: bytes | str) -> bool:
        return isinstance(message, str) and self._handle_control(message) in {
            "Cleared",
            "Error",
        }

    def _decode_cycle_message(self, message: bytes | str) -> tuple[TTSEvent | None, bool | None]:
        if isinstance(message, bytes):
            event = self._make_audio_event(message, self._source_format) if message else None
            return event, None
        return None, self._terminal_cycle_state(self._handle_control(message))

    async def _synthesize_locked(self, text: str) -> AsyncGenerator[TTSEvent, None]:
        self._start_synthesis()
        self._synthesis_owner = asyncio.current_task()
        cycle_done = asyncio.Event()
        self._cycle_done = cycle_done
        cycle_completed = False
        terminal_received = False
        # Not set before the text is sent: a retry of the first connect also calls
        # ``_replay_request``, which would send it twice.
        self._pending_text = None

        try:
            ws = await self._ensure_flush_capacity()

            await self._send_speak_and_flush(ws, text)

            self._pending_text = text

            async for message in ws.recv_iter():
                if self._cancelled:
                    # What comes before Cleared belongs to the utterance that was cancelled.
                    if self._cancelled_cycle_finished(message):
                        cycle_completed = True
                        break
                    continue

                event, terminal = self._decode_cycle_message(message)
                if event is not None:
                    yield event
                if terminal is not None:
                    terminal_received = True
                    cycle_completed = terminal
                    break
            if not self._cancelled and not terminal_received:
                raise ConnectionError(
                    "Deepgram TTS stream ended before a terminal Flushed/Error response"
                ) from ws.last_drop
            tail = self._finish_audio_event(emit=cycle_completed)
            if tail is not None:
                yield tail

        except Exception as exc:
            if not self._cancelled:
                self._report_failure(exc)
                raise
        finally:
            await self._finish_cycle(cycle_done, completed=cycle_completed)

    async def _send_speak_and_flush(self, ws: ReconnectingWebSocket, text: str) -> None:
        """Send one utterance, without a ``Clear`` or a second utterance in between."""
        async with self._send_lock:
            await self._send_speak_and_flush_unlocked(ws, text)

    async def _send_speak_and_flush_unlocked(
        self,
        ws: ReconnectingWebSocket,
        text: str,
    ) -> None:
        if self._cancelled or self._ws is not ws:
            if self._ws is ws:
                await self._close_ws()
            return
        await ws.send(json.dumps({"type": "Speak", "text": text}))
        if self._cancelled or self._ws is not ws:
            return
        await ws.send(json.dumps({"type": "Flush"}))
        self._record_flush()

    async def _finish_cycle(self, cycle_done: asyncio.Event, *, completed: bool) -> None:
        """End the utterance, and wake ``cancel`` when all is cleaned up."""
        try:
            # Old audio may still come on this socket, and the next utterance could not tell.
            if not completed:
                await self._close_ws()
        finally:
            self._pending_text = None
            if self._cycle_done is cycle_done:
                self._cycle_done = None
            self._synthesis_owner = None
            self._end_synthesis()
            cycle_done.set()

    async def cancel(self) -> None:
        """Stop the utterance with ``Clear``, or by closing the socket when that is not safe."""
        was_active = self.is_active
        await super().cancel()
        ws = self._ws
        # A session also cancels when nothing is spoken. That must not cost the warm socket.
        if not was_active or ws is None:
            return
        owner = self._synthesis_owner
        cycle_done = self._cycle_done
        # The text is being sent right now. A Clear could arrive before it, and the audio would
        # play in the next utterance.
        if self._send_lock.locked():
            await self._close_ws()
            return
        try:
            async with self._send_lock:
                if self._ws is not ws:
                    return
                await ws.send(json.dumps({"type": "Clear"}))
        except Exception:
            logger.debug("Error sending Deepgram Clear; closing socket", exc_info=True)
            await self._close_ws()
            return
        # The task that reads the answer is this one, or none, so nobody would see Cleared.
        if asyncio.current_task() is owner or cycle_done is None:
            await self._close_ws()
            return
        try:
            await asyncio.wait_for(cycle_done.wait(), timeout=self._config.clear_timeout_s)
        except TimeoutError:
            logger.debug("Deepgram Clear acknowledgement timed out; closing socket")
            await self._close_ws()

    def _report_error_message(self, msg: dict[str, Any]) -> None:
        message = msg.get("description") or msg.get("message") or msg.get("reason")
        self._report_server_error(message, code=msg.get("code"))

    def version_info(self) -> dict[str, str]:
        return make_version_info(
            "deepgram",
            model=self._config.model,
            api_version="v1",
            package="websockets",
        )
