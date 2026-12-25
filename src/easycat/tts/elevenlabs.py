"""ElevenLabs TTS provider implementation."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Any, ClassVar

from easycat._internal.extras import get_package_version
from easycat._internal.numeric import is_finite_number
from easycat.audio.format import AudioFormat
from easycat.events import TTSEvent
from easycat.reconnecting_ws import ReconnectCallback, ReconnectingWebSocket
from easycat.tts._http_base import _HTTPTTSBase
from easycat.tts._multi_context_base import _MultiContextTTSBase
from easycat.tts._multi_context_ws import (
    MultiContextWSManager,
    _Context,
    validate_context_queue_maxsize,
)
from easycat.tts._websocket_base import WebSocketTTSConfig
from easycat.tts.base import _AudioConversionState

# ElevenLabs serves these model families over HTTP only.
_HTTP_ONLY_MODELS = ("eleven_v3", "eleven_v4")


@dataclass
class ElevenLabsTTSConfig(WebSocketTTSConfig):
    """Settings for ElevenLabs voices.

    The model selects the connection. ``eleven_v3`` and newer models answer one HTTP request
    per utterance. All others share one WebSocket, which starts to speak sooner, and only
    they use the settings from ``auto_mode`` on and the ``reconnect_*`` settings.
    """

    # PCM is the only format that needs no decoder.
    _wire_rates: ClassVar[tuple[int, ...]] = (16000, 22050, 24000, 44100)

    api_key: str = field(default="", repr=False)
    voice: str = "EXAVITQu4vr4xnSDxMaL"  # Sarah
    # The fastest model, about 75 ms to first audio. ``eleven_v3`` is the most expressive.
    model: str = "eleven_flash_v2_5"
    stability: float = 0.5
    similarity_boost: float = 0.75
    # From 0.0 to 1.0. More style is slower and less stable, and some models ignore it.
    style: float = 0.0
    use_speaker_boost: bool = True
    # Whether numbers, dates and the like are spelled out: "auto", "on" or "off".
    # ``eleven_flash_v2_5`` accepts "on" only with an Enterprise plan.
    apply_text_normalization: str = "auto"
    base_url: str = "https://api.elevenlabs.io/v1"
    # Speak each text at once. EasyCat sends whole sentences, so nothing is gained by waiting
    # for more.
    auto_mode: bool = True
    # The server closes an utterance that gets no text for this many seconds.
    inactivity_timeout: int = 20
    # How many messages may wait for a slow reader, per utterance.
    context_queue_maxsize: int = 256

    def __post_init__(self) -> None:
        super().__post_init__()
        validate_context_queue_maxsize(self.context_queue_maxsize, provider="ElevenLabs")
        if self.sample_rate not in self._wire_rates:
            raise ValueError(
                f"ElevenLabs sample_rate must be one of {self._wire_rates}, "
                f"got {self.sample_rate!r}"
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
        if not 1 <= self.inactivity_timeout <= 180:
            raise ValueError(
                "ElevenLabs inactivity_timeout must be in [1, 180] seconds, "
                f"got {self.inactivity_timeout}"
            )

    @property
    def uses_http(self) -> bool:
        return self.model.startswith(_HTTP_ONLY_MODELS)

    def _voice_settings(self) -> dict[str, float | bool]:
        return {
            "stability": self.stability,
            "similarity_boost": self.similarity_boost,
            "style": self.style,
            "use_speaker_boost": self.use_speaker_boost,
        }


def elevenlabs_tts(config: ElevenLabsTTSConfig) -> ElevenLabsTTS | ElevenLabsHTTPTTS:
    """Build the provider for the connection that the model of *config* needs."""
    return ElevenLabsHTTPTTS(config) if config.uses_http else ElevenLabsTTS(config)


class ElevenLabsHTTPTTS(_HTTPTTSBase):
    """Speaks with ElevenLabs' HTTP streaming endpoint, which serves every model."""

    _provider_error_name = "elevenlabs"
    _provider_log_label = "ElevenLabs"

    def __init__(self, config: ElevenLabsTTSConfig) -> None:
        super().__init__(
            config,
            base_url=config.base_url,
            headers={"xi-api-key": config.api_key},
            source_format=AudioFormat(sample_rate=config.sample_rate, channels=1, sample_width=2),
            warmup_path=f"/voices/{config.voice}",
            warmup_timeout_s=config.warmup_timeout_s,
        )

    def _speech_request(self, text: str) -> dict[str, Any]:
        config = self._config
        return {
            "url": f"/text-to-speech/{config.voice}/stream",
            "params": {"output_format": f"pcm_{config.sample_rate}"},
            "json": {
                "text": text,
                "model_id": config.model,
                "voice_settings": config._voice_settings(),
                "apply_text_normalization": config.apply_text_normalization,
            },
        }


class ElevenLabsTTS(_MultiContextTTSBase):
    """Speaks with ElevenLabs' ``/multi-stream-input`` WebSocket.

    One socket opens when the session starts and stays open. Each utterance has its own
    context on it, so an interruption closes the context and not the socket.

    Two tradeoffs: when the connection drops in the middle of an utterance, the utterance
    starts again from the top, and after a long silence the server may close the socket, so
    the next utterance connects again.
    """

    _provider_error_name = "elevenlabs"
    _provider_log_label = "ElevenLabs"
    # Responses spell the context id in camelCase; requests use ``context_id``.
    _context_key = "contextId"

    def __init__(self, config: ElevenLabsTTSConfig) -> None:
        if config.uses_http:
            raise ValueError(
                f"ElevenLabs does not serve {config.model!r} over WebSocket. "
                "Use create_tts() or ElevenLabsHTTPTTS."
            )
        super().__init__(config)

    # ── Multi-context wire format ─────────────────────────────────

    def _multi_stream_url(self) -> str:
        return (
            f"{self._config.base_url.replace('http', 'ws', 1)}"
            f"/text-to-speech/{self._config.voice}"
            f"/multi-stream-input?model_id={self._config.model}"
            f"&output_format=pcm_{self._config.sample_rate}"
            f"&apply_text_normalization={self._config.apply_text_normalization}"
            f"&inactivity_timeout={self._config.inactivity_timeout}"
            f"&auto_mode={str(self._config.auto_mode).lower()}"
        )

    def _build_multi_ws(self, on_reconnect: ReconnectCallback) -> ReconnectingWebSocket:
        headers = {"xi-api-key": self._config.api_key}
        return self._make_ws(self._multi_stream_url(), headers, on_reconnect)

    def _context_request_frames(self, text: str, context_id: str) -> list[str]:
        init = {
            "text": " ",
            "voice_settings": self._config._voice_settings(),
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
        if isinstance(parsed, dict) and (message := _error_message(parsed)):
            self._report_server_error(message)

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
        if message := _error_message(data):
            self._report_server_error(message)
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

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "elevenlabs",
            "model": self._config.model,
            "api_version": "v1",
            "sdk_version": get_package_version("websockets"),
        }


def _error_message(frame: dict[str, Any]) -> object:
    """Return what went wrong, or ``None`` when *frame* is not an error.

    ``message`` is the full sentence and ``error`` the short code.
    """
    return frame.get("message") or frame.get("error")
