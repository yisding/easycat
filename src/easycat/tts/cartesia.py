"""Cartesia TTS (Sonic) WebSocket provider."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any

from easycat._internal.extras import get_package_version
from easycat.events import TTSEvent
from easycat.reconnecting_ws import ReconnectCallback, ReconnectingWebSocket
from easycat.tts._multi_context_base import _MultiContextTTSBase
from easycat.tts._multi_context_ws import (
    MultiContextWSManager,
    _Context,
    validate_context_queue_maxsize,
)
from easycat.tts._websocket_base import WebSocketTTSConfig
from easycat.tts.base import _AudioConversionState


@dataclass
class CartesiaTTSConfig(WebSocketTTSConfig):
    """Settings for Cartesia's Sonic voices."""

    api_key: str = field(default="", repr=False)
    # ``sonic-3`` has the best balance of quality and speed (about 90 ms to first audio).
    # ``sonic-3.5`` sounds the most natural, and ``sonic-turbo`` is the fastest (about 40 ms).
    model: str = "sonic-3"
    # The voice of Cartesia's own examples. Cartesia has no voice names, only ids.
    voice: str = "6ccbfb76-1fc6-48f7-b71d-91ac6298247b"
    language: str = "en"
    # ``None`` keeps the default of the model. Speed is 0.6 to 1.5 and volume 0.5 to 2.0.
    # Emotion is a mood such as "neutral", "angry", "excited" or "sad".
    speed: float | None = None
    volume: float | None = None
    emotion: str | None = None
    add_timestamps: bool = True
    max_buffer_delay_ms: int | None = None
    cartesia_version: str = "2026-03-01"
    base_url: str = "wss://api.cartesia.ai/tts/websocket"
    # How many messages may wait for a slow reader, per utterance.
    context_queue_maxsize: int = 256

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_context_queue_maxsize(self.context_queue_maxsize, provider="Cartesia")
        if self.speed is not None and not 0.6 <= self.speed <= 1.5:
            raise ValueError(f"Cartesia speed must be in [0.6, 1.5], got {self.speed}")
        if self.volume is not None and not 0.5 <= self.volume <= 2.0:
            raise ValueError(f"Cartesia volume must be in [0.5, 2.0], got {self.volume}")


class CartesiaTTS(_MultiContextTTSBase):
    """TTS provider using Cartesia's Sonic WebSocket API.

    One multi-context WebSocket is warmed at session startup and reused across
    turns, which removes connection setup from reply latency. Each utterance is
    scoped by a fresh ``context_id``, and barge-in cancels just that context
    (falling back to a full socket close). Synthesis requests are sent as JSON
    frames and audio arrives in base64-encoded ``chunk`` messages.

    Two accepted tradeoffs: a mid-stream reconnect replays the utterance from
    the top, so audio already emitted is repeated, and a socket the server
    closed after a very long idle gap is reconnected on the next utterance.
    """

    _provider_error_name = "cartesia"
    _provider_log_label = "Cartesia"

    # ── Multi-context wire format ─────────────────────────────────

    def _build_multi_ws(self, on_reconnect: ReconnectCallback) -> ReconnectingWebSocket:
        headers = {
            "X-API-Key": self._config.api_key,
            "Cartesia-Version": self._config.cartesia_version,
        }
        return self._make_ws(self._config.base_url, headers, on_reconnect)

    def _context_request_frames(self, text: str, context_id: str) -> list[str]:
        return [json.dumps(self._build_request(text, context_id))]

    def _context_cancel_frames(self, context_id: str) -> list[str]:
        return [json.dumps({"context_id": context_id, "cancel": True})]

    def _on_global_frame(self, parsed: Any) -> None:
        if isinstance(parsed, dict) and parsed.get("type") == "error":
            self._report_error_message(parsed)

    async def _release_context(
        self,
        mgr: MultiContextWSManager,
        ctx: _Context,
        *,
        terminal_received: bool,
    ) -> None:
        if terminal_received or ctx.cancelled or ctx.done.is_set():
            mgr.finish_context(ctx)
            return
        # The consumer can stop early (for example after the first audio chunk).
        # Tell Cartesia to stop that remote context before unregistering it
        # locally, or it keeps producing billed audio as unroutable late frames.
        await mgr.cancel_context(ctx)

    def _decode_message(
        self,
        msg: dict[str, Any],
        *,
        state: _AudioConversionState | None = None,
    ) -> tuple[list[TTSEvent], bool]:
        """Decode one parsed Cartesia message into (events, is_terminal).

        Emits a provider error internally for ``error`` frames.
        """
        msg_type = msg.get("type")
        if msg_type == "chunk":
            events: list[TTSEvent] = []
            data_b64 = msg.get("data")
            if data_b64:
                audio_bytes = base64.b64decode(data_b64, validate=True)
                if audio_bytes:
                    event = self._make_audio_event(
                        audio_bytes,
                        self._source_format,
                        state=state,
                    )
                    if event is not None:
                        events.append(event)
            return events, bool(msg.get("done"))
        if msg_type == "timestamps":
            word_ts = msg.get("word_timestamps")
            return ([self._make_markers_event([word_ts])] if word_ts else []), False
        if msg_type == "done":
            return [], True
        if msg_type == "error":
            self._report_error_message(msg)
            return [], True
        return [], False

    def _build_request(self, text: str, context_id: str) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model_id": self._config.model,
            "transcript": text,
            "context_id": context_id,
            "voice": {"mode": "id", "id": self._config.voice},
            "language": self._config.language,
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": self._config.sample_rate,
            },
            "continue": False,
            "add_timestamps": self._config.add_timestamps,
        }
        if self._config.max_buffer_delay_ms is not None:
            request["max_buffer_delay_ms"] = self._config.max_buffer_delay_ms
        # Sonic-3/3.5 speed/volume/emotion controls travel under
        # ``generation_config``; only include the keys the caller set so the
        # model default applies otherwise.
        generation_config = {
            key: value
            for key, value in (
                ("speed", self._config.speed),
                ("volume", self._config.volume),
                ("emotion", self._config.emotion),
            )
            if value is not None
        }
        if generation_config:
            request["generation_config"] = generation_config
        return request

    def _report_error_message(self, msg: dict[str, Any]) -> None:
        self._report_server_error(
            msg.get("message") or msg.get("title"),
            code=msg.get("code"),
            status_code=msg.get("status_code"),
        )

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "cartesia",
            "model": self._config.model,
            "api_version": self._config.cartesia_version,
            "sdk_version": get_package_version("websockets"),
        }
