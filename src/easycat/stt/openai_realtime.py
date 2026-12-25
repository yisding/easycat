"""Speech-to-text with OpenAI's Realtime API.

Audio goes out while the caller speaks, so the transcript is ready sooner than with
:class:`OpenAISTT`, which sends the whole turn at its end. OpenAI charges other prices for it:
https://openai.com/pricing.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from easycat._internal.extras import make_version_info
from easycat._internal.numeric import require_positive_number
from easycat.audio.convert import PCM16StreamResampler
from easycat.audio.format import AudioChunk
from easycat.events import STTEvent, STTEventType
from easycat.stt._persistent_base import PersistentWebSocketSTT

# OpenAI Realtime API expects 24 kHz PCM16 mono input by default.
_REALTIME_SAMPLE_RATE = 24000

logger = logging.getLogger(__name__)


@dataclass
class OpenAIRealtimeSTTConfig:
    """Settings for speech-to-text with OpenAI's Realtime API."""

    api_key: str = field(default="", repr=False)
    model: str = "gpt-realtime-whisper"
    language: str | None = None
    # Optional latency/accuracy tradeoff for ``gpt-realtime-whisper``.
    # Supported by OpenAI: minimal, low, medium, high, xhigh.
    delay: str | None = None
    base_url: str = "wss://api.openai.com/v1/realtime"
    # How long to wait for the final of the turn before the partial takes its place. OpenAI
    # sometimes needs seconds for it, and callers notice a slow answer more than a word
    # that is slightly wrong.
    final_transcript_timeout_s: float = 0.9
    # Optional WebSocket factory override for testing.
    # Signature: async (url, **kwargs) -> connection
    ws_connect: Any = field(default=None, repr=False)
    # Optional EventBus for reconnect observability
    event_bus: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        require_positive_number(
            "OpenAIRealtimeSTTConfig.final_transcript_timeout_s", self.final_transcript_timeout_s
        )


class OpenAIRealtimeSTT(PersistentWebSocketSTT):
    """Streaming speech-to-text with OpenAI's Realtime API.

    One socket serves many turns. A commit ends a turn and empties the audio buffer of the
    server. EasyCat decides when, so the turn detection of OpenAI is off.
    """

    _provider_error_name = "openai-realtime"
    _provider_log_label = "OpenAI Realtime"
    _provider_name = "openai_realtime_stt"

    def __init__(self, config: OpenAIRealtimeSTTConfig) -> None:
        super().__init__()
        self._config = config
        self._final_received: asyncio.Event | None = None
        self._audio_pending_commit: bool = False
        # What the server has in its buffer, to know whether it would accept a commit.
        self._bytes_since_last_commit: int = 0
        self._session_ready: asyncio.Future[None] | None = None
        # The partial has become the final after a timeout, so the next ``.completed`` message
        # comes too late. The next commit resets this.
        self._dropping_pending_final: bool = False
        self._commit_pending: bool = False
        self._final_wait_timed_out: bool = False
        self._audio_resampler = PCM16StreamResampler(_REALTIME_SAMPLE_RATE)

    def _websocket_url(self) -> str:
        """Build the Realtime WebSocket URL for transcription mode."""
        parts = urlsplit(self._config.base_url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query.setdefault("intent", "transcription")
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )

    async def _on_start(self) -> None:
        self._reset_logical_turn_state()
        await self._ensure_connection()

    def _reset_logical_turn_state(self) -> None:
        """Reset state that belongs to one EasyCat voice turn."""
        self._reset_transcript()
        self._audio_pending_commit = False
        self._bytes_since_last_commit = 0
        self._final_received = None
        self._dropping_pending_final = False
        self._commit_pending = False
        self._final_wait_timed_out = False
        self._audio_resampler.reset()

    async def _open_connection(self) -> None:
        url = self._websocket_url()
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
        }

        loop = asyncio.get_running_loop()
        self._session_ready = loop.create_future()
        await self._connect_websocket(
            url=url,
            headers=headers,
            connect_fn=self._config.ws_connect,
            on_reconnect=self._on_reconnect,
        )
        try:
            await self._send_session_update()
            await asyncio.wait_for(self._session_ready, timeout=5.0)
        except TimeoutError as exc:
            raise TimeoutError("timed out waiting for OpenAI Realtime session.update") from exc
        except Exception:
            ready = self._session_ready
            if ready.done() and (refusal := ready.exception()):
                raise refusal from None  # Says why, such as a wrong key.
            raise

    async def _discard_connection(self) -> None:
        await super()._discard_connection()
        self._session_ready = None
        self._reset_logical_turn_state()

    async def _send_session_update(self) -> None:
        """Set up the session. On a new connection, the audio buffer of the server is empty."""
        assert self._ws is not None
        self._reset_logical_turn_state()
        transcription: dict[str, Any] = {"model": self._config.model}
        if self._config.language:
            transcription["language"] = self._config.language
        if self._config.delay:
            transcription["delay"] = self._config.delay
        session_update: dict[str, Any] = {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {
                            "type": "audio/pcm",
                            "rate": _REALTIME_SAMPLE_RATE,
                        },
                        "transcription": transcription,
                        # Disable server-side VAD — EasyCat's VAD handles turns.
                        "turn_detection": None,
                    }
                },
            },
        }
        await self._ws.send(json.dumps(session_update))

    async def _on_reconnect(self) -> None:
        """Contain the dropped socket's turn before configuring its replacement."""
        self._keep_words_after_drop(server_ends_turn=False)
        if self._final_received is not None:
            self._final_received.set()
        self._reset_logical_turn_state()
        await self._send_session_update()

    async def _on_audio(self, chunk: AudioChunk) -> None:
        if self._ws is not None:
            data = self._audio_resampler.process(
                chunk.data,
                chunk.format.sample_rate,
            )
            await self._append_audio(data)

    async def _on_commit_segment(self) -> bool:
        return await self._send_commit(wait_for_final=False)

    def pending_commit_bytes(self) -> int | None:
        """Bytes since the last commit, for the journal (see ``PendingCommitReporter``)."""
        return self._bytes_since_last_commit

    async def _on_end(self) -> None:
        await self._flush_audio_resampler()
        if self._ws is not None and self._audio_pending_commit:
            committed = await self._send_commit(wait_for_final=True)
            if not committed and self._audio_pending_commit:  # noqa: SIM102 nested branches preserve decision context
                if not await self._clear_input_buffer():
                    self._final_wait_timed_out = True
        elif self._commit_pending and self._final_received is not None:
            # ``commit_segment`` does not wait for its final, which must not get into the next
            # turn.
            await self._await_final(self._final_received)

        self._final_received = None
        self._session_ready = None
        if not self._final_wait_timed_out:
            self._reset_transcript()
            return
        try:
            # The server keeps the socket open after the final transcript.
            await self._close_active_websocket(close_before_drain=True)
        finally:
            self._reset_logical_turn_state()

    async def _append_audio(self, data: bytes) -> None:
        if self._ws is None or not data:
            return
        audio_b64 = base64.b64encode(data).decode("ascii")
        await self._ws.send(
            json.dumps(
                {
                    "type": "input_audio_buffer.append",
                    "audio": audio_b64,
                }
            )
        )
        self._audio_pending_commit = True
        self._bytes_since_last_commit += len(data)

    async def _flush_audio_resampler(self) -> None:
        if not self._connection_is_lost:
            await self._append_audio(self._audio_resampler.finish())

    async def _clear_input_buffer(self) -> bool:
        """Discard an uncommittable short tail before reusing the session."""
        cleared = await self._send_json_control(
            {"type": "input_audio_buffer.clear"},
            label="OpenAI input audio buffer clear",
        )
        if cleared:
            self._audio_pending_commit = False
            self._bytes_since_last_commit = 0
        return cleared

    # OpenAI refuses a commit of less audio with an error.
    _COMMIT_MIN_BYTES = _REALTIME_SAMPLE_RATE * 2 // 10  # 100ms of PCM16 mono

    async def _send_commit(self, *, wait_for_final: bool) -> bool:
        ws = self._ws
        if ws is None:
            return False

        # One commit at a time: the answer does not say which one it belongs to.
        if self._commit_pending:
            if self._final_wait_timed_out:
                return False
            previous_final = self._final_received
            if previous_final is None:
                return False
            await self._await_final(previous_final)
            if self._commit_pending:
                return False

        committable_bytes = (
            self._bytes_since_last_commit + self._audio_resampler.pending_output_bytes
        )
        if committable_bytes == 0:
            return False
        if committable_bytes < self._COMMIT_MIN_BYTES:
            # Keep the counts: the server has this audio, and the next commit covers it too.
            logger.debug(
                "Skipping input_audio_buffer.commit: only %d bytes (<%d min)",
                committable_bytes,
                self._COMMIT_MIN_BYTES,
            )
            return False

        # After the check: a flush in the middle of speech would make a click.
        await self._flush_audio_resampler()
        final_received = asyncio.Event()
        self._final_received = final_received
        self._commit_pending = True
        self._final_wait_timed_out = False
        self._dropping_pending_final = False
        try:
            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        except Exception:
            logger.debug("Error sending input_audio_buffer.commit", exc_info=True)
            self._commit_pending = False
            if self._final_received is final_received:
                self._final_received = None
            return False

        self._audio_pending_commit = False
        self._bytes_since_last_commit = 0
        if wait_for_final:
            await self._await_final(final_received)
        return True

    async def _await_final(self, final_received: asyncio.Event) -> None:
        """Bound the final wait and mark the socket unsafe after a timeout."""
        timeout_s = self._config.final_transcript_timeout_s
        try:
            await asyncio.wait_for(final_received.wait(), timeout=timeout_s)
        except TimeoutError:
            # The partial becomes the final, and ``_on_end`` closes the socket.
            self._final_wait_timed_out = True
            logger.warning(
                "Timed out after %.1fs waiting for OpenAI Realtime final; "
                "promoting %d-char partial and reconnecting",
                timeout_s,
                len(self._partial_text),
            )
            if self._promote_partial():
                self._dropping_pending_final = True

    def _on_receive_loop_end(self) -> None:
        """Fail a start that still waits for the session to be ready."""
        if self._session_ready is not None and not self._session_ready.done():
            self._session_ready.set_exception(
                RuntimeError("OpenAI Realtime connection closed before session was ready")
            )

    def _handle_json_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type", "")

        if msg_type == "conversation.item.input_audio_transcription.delta":
            delta = msg.get("delta", "")
            if delta:
                self._report_partial(
                    STTEvent(type=STTEventType.PARTIAL, text=self._partial_text + delta)
                )

        elif msg_type == "conversation.item.input_audio_transcription.completed":
            self._commit_pending = False
            if self._dropping_pending_final:
                # The partial has become the final already, after a timeout.
                logger.debug("Dropping late OpenAI Realtime .completed (already promoted partial)")
                self._dropping_pending_final = False
                self._reset_transcript()
            elif transcript := msg.get("transcript", ""):
                self._report_final(STTEvent(type=STTEventType.FINAL, text=transcript))
            else:
                self._promote_partial()
            if self._final_received is not None:
                self._final_received.set()

        elif msg_type == "error":
            error = msg.get("error", {})
            error_msg = error.get("message", str(error)) if isinstance(error, dict) else str(error)
            error_code = error.get("code") if isinstance(error, dict) else None
            logger.warning("OpenAI Realtime API error: %s", error_msg)
            self._emit_provider_error(
                RuntimeError(error_msg),
                code=error_code,
                buffer_bytes=self._bytes_since_last_commit,
            )
            if self._session_ready is not None and not self._session_ready.done():
                self._session_ready.set_exception(RuntimeError(error_msg))

        elif msg_type in (
            "session.created",
            "session.updated",
            "transcription_session.updated",
        ):
            logger.debug("OpenAI Realtime: %s", msg_type)
            if msg_type in ("session.updated", "transcription_session.updated"):  # noqa: SIM102 nested branches preserve decision context
                if self._session_ready is not None and not self._session_ready.done():
                    self._session_ready.set_result(None)

    def version_info(self) -> dict[str, str]:
        return make_version_info(
            "openai-realtime",
            model=self._config.model,
            api_version="v1",
            package="websockets",
        )
