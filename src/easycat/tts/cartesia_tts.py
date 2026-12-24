"""Cartesia TTS (Sonic) WebSocket provider."""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from typing import Any, ClassVar

from easycat._numeric import is_finite_number
from easycat._provider_helpers import get_package_version
from easycat.audio_format import PCM16_MONO_24K, AudioFormat
from easycat.events import TTSEvent
from easycat.reconnecting_ws import ReconnectConfig, ReconnectingWebSocket
from easycat.tts._multi_context_base import _MultiContextTTSBase
from easycat.tts._multi_context_ws import (
    MultiContextWSManager,
    _Context,
    validate_context_queue_maxsize,
)
from easycat.tts.base import _AudioConversionState

logger = logging.getLogger(__name__)


# Byte-width per sample for each encoding Cartesia returns on the wire.
# Only PCM16 is decoded into the internal audio contract in v1; float32
# / μ-law support belongs to the telephony-native output plan.
_ENCODING_SAMPLE_WIDTH: dict[str, int] = {
    "pcm_s16le": 2,
}


@dataclass
class CartesiaTTSConfig:
    """Configuration for the Cartesia TTS (Sonic) WebSocket provider."""

    # Name of the model field on this config — read by ``parse_tts_string``
    # to know that ``"cartesia/<model>"`` shortcuts populate ``model_id``
    # rather than the conventional ``model``.
    MODEL_FIELD: ClassVar[str] = "model_id"

    api_key: str = field(default="", repr=False)
    # Sonic-3 is the default — best quality/latency balance (~90ms TTFA).
    # Use ``sonic-3.5`` for Cartesia's latest, highest-naturalness profile,
    # ``sonic-turbo`` (~40ms TTFA) for latency-critical templates, or
    # ``sonic-2`` for the prior-gen quality profile.
    model_id: str = "sonic-3"
    # The public voice id used throughout Cartesia's own docs examples.
    # Override for production — Cartesia does not expose stable symbolic
    # voice names.
    voice_id: str = "6ccbfb76-1fc6-48f7-b71d-91ac6298247b"
    language: str = "en"
    encoding: str = "pcm_s16le"
    sample_rate: int = 24000
    cartesia_version: str = "2026-03-01"
    base_url: str = "wss://api.cartesia.ai/tts/websocket"
    add_timestamps: bool = True
    max_buffer_delay_ms: int | None = None
    # Sonic-3/3.5 generation controls, sent under ``generation_config`` only
    # when set. ``speed`` ∈ [0.6, 1.5], ``volume`` ∈ [0.5, 2.0], ``emotion``
    # is a named mood ("neutral", "angry", "excited", "sad", …). ``None``
    # leaves the model default in place.
    speed: float | None = None
    volume: float | None = None
    emotion: str | None = None
    output_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_24K)
    event_bus: object | None = None
    # Reconnect tuning for the synthesis WebSocket. Defaults match
    # ReconnectConfig; lower max_retries to fail fast and defer to
    # turn-level retry, or raise it for flaky links.
    reconnect_max_retries: int = 3
    reconnect_base_delay: float = 1.0
    reconnect_max_delay: float = 30.0
    # Keep best-effort session startup bounded even when synthesis itself uses
    # unlimited reconnects. A timed-out attempt is discarded and first use
    # retries with the normal synthesis policy.
    warmup_timeout_s: float = 5.0
    # Bounded per-context queue for the shared demux reader.
    context_queue_maxsize: int = 256

    def __post_init__(self) -> None:
        validate_context_queue_maxsize(self.context_queue_maxsize, provider="Cartesia")
        if self.encoding not in _ENCODING_SAMPLE_WIDTH:
            supported = ", ".join(sorted(_ENCODING_SAMPLE_WIDTH))
            raise ValueError(
                f"Unsupported Cartesia encoding: {self.encoding!r}. "
                f"Only PCM encodings are supported in v1: {supported}. "
                "μ-law / float32 support is tracked separately."
            )
        if self.speed is not None and not 0.6 <= self.speed <= 1.5:
            raise ValueError(f"Cartesia speed must be in [0.6, 1.5], got {self.speed}")
        if self.volume is not None and not 0.5 <= self.volume <= 2.0:
            raise ValueError(f"Cartesia volume must be in [0.5, 2.0], got {self.volume}")
        if not is_finite_number(self.warmup_timeout_s) or self.warmup_timeout_s <= 0:
            raise ValueError("Cartesia warmup_timeout_s must be a finite number > 0")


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

    def __init__(self, config: CartesiaTTSConfig) -> None:
        super().__init__(output_format=config.output_format)
        self._config = config
        self._source_format = AudioFormat(
            sample_rate=config.sample_rate,
            channels=1,
            sample_width=_ENCODING_SAMPLE_WIDTH[config.encoding],
        )

    # ── Multi-context wire format ─────────────────────────────────

    def _build_multi_ws(self, on_reconnect) -> ReconnectingWebSocket:
        return ReconnectingWebSocket(
            url=self._config.base_url,
            config=ReconnectConfig(
                extra_headers={
                    "X-API-Key": self._config.api_key,
                    "Cartesia-Version": self._config.cartesia_version,
                },
                max_retries=self._config.reconnect_max_retries,
                base_delay=self._config.reconnect_base_delay,
                max_delay=self._config.reconnect_max_delay,
            ),
            event_bus=self._config.event_bus,
            provider_name="cartesia_tts",
            on_reconnect=on_reconnect,
        )

    def _context_request_frames(self, text: str, context_id: str) -> list[str]:
        return [json.dumps(self._build_request(text, context_id))]

    def _context_cancel_frames(self, context_id: str) -> list[str]:
        return [json.dumps({"context_id": context_id, "cancel": True})]

    def _on_global_frame(self, parsed: Any) -> None:
        if isinstance(parsed, dict) and parsed.get("type") == "error":
            self._emit_provider_error_from_msg(parsed)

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
            self._emit_provider_error_from_msg(msg)
            return [], True
        return [], False

    def _build_request(self, text: str, context_id: str) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model_id": self._config.model_id,
            "transcript": text,
            "context_id": context_id,
            "voice": {"mode": "id", "id": self._config.voice_id},
            "language": self._config.language,
            "output_format": {
                "container": "raw",
                "encoding": self._config.encoding,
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

    def _report_synthesis_failure(self, exc: Exception) -> None:
        logger.error("Cartesia TTS error: %s", exc)
        self._emit_provider_error(exc)

    def _emit_provider_error_from_msg(self, msg: dict[str, Any]) -> None:
        message = msg.get("message") or msg.get("title") or "Cartesia TTS error"
        exc = RuntimeError(f"Cartesia TTS error: {message}")
        self._emit_provider_error(
            exc,
            code=msg.get("code"),
            status_code=msg.get("status_code"),
        )

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "cartesia",
            "model": self._config.model_id,
            "api_version": self._config.cartesia_version,
            "sdk_version": get_package_version("websockets"),
        }
