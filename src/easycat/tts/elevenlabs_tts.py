"""ElevenLabs TTS provider implementation."""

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

# Model families the ElevenLabs WebSocket endpoints reject.
_NO_WEBSOCKET_MODELS = ("eleven_v3", "eleven_v4")

# Map ElevenLabs output_format strings to AudioFormat.
# Only raw PCM formats are supported; compressed formats (mp3, opus, ulaw)
# would require a decoder and must not be silently treated as PCM.
_ELEVENLABS_FORMAT_MAP: dict[str, AudioFormat] = {
    "pcm_16000": AudioFormat(sample_rate=16000, channels=1, sample_width=2),
    "pcm_22050": AudioFormat(sample_rate=22050, channels=1, sample_width=2),
    "pcm_24000": AudioFormat(sample_rate=24000, channels=1, sample_width=2),
    "pcm_44100": AudioFormat(sample_rate=44100, channels=1, sample_width=2),
}


@dataclass
class ElevenLabsTTSConfig:
    """Configuration for the ElevenLabs TTS provider."""

    # Name of the model field on this config — read by ``parse_tts_string``
    # to know that ``"elevenlabs/<model>"`` shortcuts populate ``model_id``
    # rather than the conventional ``model``.
    MODEL_FIELD: ClassVar[str] = "model_id"

    api_key: str = field(default="", repr=False)
    voice_id: str = "EXAVITQu4vr4xnSDxMaL"  # Sarah (default)
    # ``eleven_monolingual_v1`` / ``eleven_multilingual_v1`` are deprecated
    # and rejected on newer accounts (free tier refuses with 1008 policy
    # violation).  ``eleven_flash_v2_5`` is the low-latency option
    # ElevenLabs recommends for voice bots today — keeps first-byte
    # latency near 75ms, so it stays the default. ElevenLabs does not serve the
    # ``eleven_v3`` and ``eleven_v4`` families over WebSocket.
    model_id: str = "eleven_flash_v2_5"
    stability: float = 0.5
    similarity_boost: float = 0.75
    # Style exaggeration (0.0–1.0). 0.0 (default) is fastest and most stable;
    # higher values add expressivity at some latency/stability cost and are
    # ignored by models that don't support style (e.g. eleven_flash_v2_5).
    style: float = 0.0
    # Boost similarity to the original speaker. ElevenLabs' own default.
    use_speaker_boost: bool = True
    output_format: str = "pcm_24000"
    # Controls spelling-out of numbers, dates, currency, etc.
    # "auto" (default) lets the model decide, "on" forces normalization,
    # "off" disables it. Note: "on" requires an Enterprise plan for
    # ``eleven_flash_v2_5``.
    apply_text_normalization: str = "auto"
    # Disable the server's chunk schedule for the complete clauses/sentences
    # EasyCat sends, avoiding an unnecessary text-buffer wait before synthesis.
    auto_mode: bool = True
    base_url: str = "wss://api.elevenlabs.io/v1"
    audio_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_24K)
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
    # The ``inactivity_timeout`` query param of ``/multi-stream-input``: the
    # server-side idle timeout of one context, in seconds.
    inactivity_timeout: int = 20
    # Bounded per-context queue for the shared demux reader.
    context_queue_maxsize: int = 256

    def __post_init__(self) -> None:
        if self.model_id.startswith(_NO_WEBSOCKET_MODELS):
            raise ValueError(
                f"ElevenLabs does not serve {self.model_id!r} over WebSocket, which this "
                "provider uses. Use a realtime model such as 'eleven_flash_v2_5'."
            )
        validate_context_queue_maxsize(self.context_queue_maxsize, provider="ElevenLabs")
        if not is_finite_number(self.warmup_timeout_s) or self.warmup_timeout_s <= 0:
            raise ValueError("ElevenLabs warmup_timeout_s must be a finite number > 0")
        if self.output_format not in _ELEVENLABS_FORMAT_MAP:
            supported = ", ".join(sorted(_ELEVENLABS_FORMAT_MAP))
            raise ValueError(
                f"Unsupported ElevenLabs output_format: {self.output_format!r}. "
                f"Only PCM formats are supported: {supported}. "
                f"Non-PCM formats (mp3, opus, etc.) would require a decoder."
            )
        if self.apply_text_normalization not in {"auto", "on", "off"}:
            raise ValueError(
                "ElevenLabs apply_text_normalization must be 'auto', 'on', or 'off', "
                f"got {self.apply_text_normalization!r}"
            )
        for name in ("stability", "similarity_boost", "style"):
            value = getattr(self, name)
            if not is_finite_number(value) or not 0.0 <= value <= 1.0:
                raise ValueError(f"ElevenLabs {name} must be in [0.0, 1.0], got {value}")
        # Fail fast on the documented /multi-stream-input range rather than
        # deferring to a runtime API rejection.
        if not 1 <= self.inactivity_timeout <= 180:
            raise ValueError(
                "ElevenLabs inactivity_timeout must be in [1, 180] seconds, "
                f"got {self.inactivity_timeout}"
            )


class ElevenLabsTTS(_MultiContextTTSBase):
    """TTS provider using the ElevenLabs ``/multi-stream-input`` WebSocket.

    One socket is warmed at session startup and reused across turns. Each
    utterance is scoped by a fresh ``context_id``, and barge-in closes just that
    context. The provider requests PCM output directly from ElevenLabs to avoid
    MP3 decoding.

    Two accepted tradeoffs: a mid-stream reconnect replays the utterance from
    the top, so audio already emitted is repeated, and a socket the server
    closed after a very long idle gap is reconnected on the next utterance.
    """

    _provider_error_name = "elevenlabs"
    _provider_log_label = "ElevenLabs"
    # Responses carry the context id in camelCase; requests use ``context_id``.
    _context_key = "contextId"

    def __init__(self, config: ElevenLabsTTSConfig) -> None:
        super().__init__(output_format=config.audio_format)
        self._config = config
        self._source_format = _ELEVENLABS_FORMAT_MAP[config.output_format]

    def _voice_settings(self) -> dict[str, float | bool]:
        """The ``voice_settings`` payload of the first frame of a context."""
        return {
            "stability": self._config.stability,
            "similarity_boost": self._config.similarity_boost,
            "style": self._config.style,
            "use_speaker_boost": self._config.use_speaker_boost,
        }

    # ── Multi-context wire format ─────────────────────────────────

    def _multi_stream_url(self) -> str:
        return (
            f"{self._config.base_url}"
            f"/text-to-speech/{self._config.voice_id}"
            f"/multi-stream-input?model_id={self._config.model_id}"
            f"&output_format={self._config.output_format}"
            f"&apply_text_normalization={self._config.apply_text_normalization}"
            f"&inactivity_timeout={self._config.inactivity_timeout}"
            f"&auto_mode={str(self._config.auto_mode).lower()}"
        )

    def _build_multi_ws(self, on_reconnect) -> ReconnectingWebSocket:
        return ReconnectingWebSocket(
            url=self._multi_stream_url(),
            config=ReconnectConfig(
                extra_headers={"xi-api-key": self._config.api_key},
                max_retries=self._config.reconnect_max_retries,
                base_delay=self._config.reconnect_base_delay,
                max_delay=self._config.reconnect_max_delay,
            ),
            event_bus=self._config.event_bus,
            provider_name="elevenlabs_tts",
            on_reconnect=on_reconnect,
        )

    def _context_request_frames(self, text: str, context_id: str) -> list[str]:
        init = {
            "text": " ",
            "voice_settings": self._voice_settings(),
            "context_id": context_id,
        }
        return [
            json.dumps(init),
            json.dumps({"text": text, "context_id": context_id}),
            json.dumps({"text": "", "context_id": context_id}),
        ]

    def _context_cancel_frames(self, context_id: str) -> list[str]:
        return [json.dumps({"context_id": context_id, "close_context": True})]

    def _socket_close_frames(self) -> list[str]:
        return [json.dumps({"close_socket": True})]

    def _on_global_frame(self, parsed: Any) -> None:
        if not isinstance(parsed, dict):
            return
        message = parsed.get("message") or parsed.get("error")
        if message:
            self._emit_provider_error(RuntimeError(f"ElevenLabs TTS error: {message}"))

    async def _release_context(
        self,
        mgr: MultiContextWSManager,
        ctx: _Context,
        *,
        terminal_received: bool,
    ) -> None:
        if ctx.cancelled:
            mgr.finish_context(ctx)
        else:
            # ElevenLabs recommends closing completed contexts promptly;
            # otherwise rapid turns can leave up to the inactivity timeout's
            # worth of server-side contexts open.
            await mgr.cancel_context(ctx)

    # ── Decoding and errors ───────────────────────────────────────

    def _decode_message(
        self,
        data: dict[str, Any],
        *,
        state: _AudioConversionState | None = None,
    ) -> tuple[list[TTSEvent], bool]:
        """Decode one parsed ElevenLabs message into (events, is_terminal).

        A context-scoped error frame is surfaced as a provider error and ends
        the turn.
        """
        if data.get("error") or data.get("message"):
            detail = data.get("error") or data.get("message")
            self._emit_provider_error(RuntimeError(f"ElevenLabs TTS error: {detail}"))
            return [], True
        events: list[TTSEvent] = []
        if data.get("audio"):
            audio_bytes = base64.b64decode(data["audio"], validate=True)
            if audio_bytes:
                event = self._make_audio_event(
                    audio_bytes,
                    self._source_format,
                    state=state,
                )
                if event is not None:
                    events.append(event)
        if data.get("alignment"):
            events.append(self._make_markers_event([data["alignment"]]))
        # Accept both spellings of the completion flag. A missed terminal frame
        # would hang the turn until the socket closes.
        return events, bool(data.get("isFinal") or data.get("is_final"))

    def _report_synthesis_failure(self, exc: Exception) -> None:
        logger.error("ElevenLabs TTS WebSocket error: %s", exc)
        # WebSocket close codes (e.g. 1008 "policy violation" for deprecated
        # models on free tier) go in so replaying a bundle shows the server's
        # rejection reason, not just "synthesis failed".
        self._emit_provider_error(exc, ws_close_code=getattr(exc, "code", None))

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "elevenlabs",
            "model": self._config.model_id,
            "api_version": "v1",
            "sdk_version": get_package_version("websockets"),
        }
