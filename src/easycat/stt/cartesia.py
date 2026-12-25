"""Cartesia streaming STT (Ink) WebSocket provider."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from easycat._internal.extras import get_package_version
from easycat._internal.numeric import require_positive_number
from easycat.audio.convert import PCM16StreamResampler
from easycat.audio.format import AudioChunk
from easycat.events import STTEvent, STTEventType
from easycat.stt._websocket_base import WebSocketSTTBase
from easycat.stt.base import word_timestamps_from_words


@dataclass
class CartesiaSTTConfig:
    """Settings for Cartesia speech-to-text.

    There are two models. ``ink-2`` understands English only and decides from the words
    when the caller's turn is over. ``ink-whisper`` understands many languages and leaves
    that to EasyCat.
    """

    api_key: str = field(default="", repr=False)
    # ``None`` picks ink-2 for English and ink-whisper for every other language.
    model: str | None = None
    language: str = "en"
    sample_rate: int = 16000
    # For ink-whisper only; ink-2 refuses both. The server ends a segment after this much
    # sound below this volume (0.0 to 1.0). The defaults let EasyCat's own turn-taking
    # decide first.
    min_volume: float = 0.0
    max_silence_duration_secs: float = 5.0
    # How long to wait for the final of the last segment before the latest partial takes
    # its place. After a reconnect, also how long to wait for the caller to go on.
    final_transcript_timeout_s: float = 5.0
    cartesia_version: str = "2026-03-01"
    base_url: str = "wss://api.cartesia.ai/stt/websocket"
    # For tests: async (url, **kwargs) -> connection
    ws_connect: Any = field(default=None, repr=False)
    event_bus: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        require_positive_number(
            "CartesiaSTTConfig.final_transcript_timeout_s", self.final_transcript_timeout_s
        )

    @property
    def resolved_model(self) -> str:
        """The model in use: ``model`` when it is set, else the one for the language."""
        if self.model is not None:
            return self.model
        return "ink-2" if self.language.lower().startswith("en") else "ink-whisper"

    @property
    def ends_turns(self) -> bool:
        """Whether the server decides when the caller's turn is over."""
        return self.resolved_model == "ink-2"


class CartesiaSTT(WebSocketSTTBase):
    """Streaming speech-to-text with Cartesia's Ink models.

    Each stream opens a WebSocket, sends audio as binary frames and reads ``transcript``
    messages, whose ``is_final`` flag tells a partial from a final.
    """

    _provider_error_name = "cartesia"
    _provider_log_label = "Cartesia"
    _provider_name = "cartesia_stt"

    def __init__(self, config: CartesiaSTTConfig) -> None:
        super().__init__(close_timeout=config.final_transcript_timeout_s)
        self._config = config
        self._audio_resampler = PCM16StreamResampler(config.sample_rate)
        # EasyCat has asked for the final of a segment, so it ends this turn itself.
        self._finalize_pending = False

    async def _on_start(self) -> None:
        self._audio_resampler.reset()
        self._reset_transcript()
        self._finalize_pending = False
        url = self._build_url()
        headers = {
            "X-API-Key": self._config.api_key,
            "Cartesia-Version": self._config.cartesia_version,
        }
        await self._connect_websocket(
            url=url,
            headers=headers,
            connect_fn=self._config.ws_connect,
            on_reconnect=self._on_reconnect,
        )

    async def _on_reconnect(self) -> None:
        self._keep_words_after_drop(
            server_ends_turn=self._config.ends_turns and not self._finalize_pending,
            wait_s=self._config.final_transcript_timeout_s,
        )
        self._finalize_pending = False
        self._audio_resampler.reset()

    async def _on_audio(self, chunk: AudioChunk) -> None:
        await self._prepare_and_send_audio(
            lambda: self._audio_resampler.process(chunk.data, chunk.format.sample_rate)
        )

    async def _prepare_and_send_audio(self, prepare: Callable[[], bytes]) -> None:
        if self._ws is not None:
            await self._ws.send_prepared(lambda: prepare() or None)

    async def _flush_audio_resampler(self) -> None:
        await self._prepare_and_send_audio(self._audio_resampler.finish)

    async def _on_commit_segment(self) -> bool:
        self._release_cut_off_partial(ends_turn=False)
        await self._flush_audio_resampler()
        # Commands are plain text, not JSON. The server flushes and answers "flush_done".
        self._finalize_pending = True
        if not await self._send_text_control("finalize", label="Cartesia finalize"):
            self._finalize_pending = False
        return self._finalize_pending

    async def _on_end(self) -> None:
        if self._ws is not None and not self._connection_is_lost:
            await self._flush_audio_resampler()
            # The server flushes, answers "done" and hangs up.
            self._ws.expect_peer_close()
            await self._send_text_control("close", label="Cartesia close")

        await self._close_active_websocket()

    def _handle_json_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type", "")
        if msg_type == "transcript":
            self._handle_transcript(msg)
        elif msg_type == "flush_done":
            self._finalize_pending = False
        elif msg_type == "error":
            self._emit_provider_error_from_message(msg)
        # ``done`` and the ``turn.*`` events of ink-2 say nothing that the transcripts
        # and their ``is_final`` flag do not.

    def _handle_transcript(self, msg: dict[str, Any]) -> None:
        text = msg.get("text", "")
        if not text:
            return

        is_final = bool(msg.get("is_final"))
        event = STTEvent(
            type=STTEventType.FINAL if is_final else STTEventType.PARTIAL,
            text=text,
            confidence=msg.get("confidence"),
            language=msg.get("language") or self._config.language,
            word_timestamps=word_timestamps_from_words(msg.get("words")),
        )
        if is_final:
            self._finalize_pending = False
            self._report_final(event)
        else:
            self._report_partial(event)

    def _build_url(self) -> str:
        params = {
            "model": self._config.resolved_model,
            "language": self._config.language,
            "encoding": "pcm_s16le",
            "sample_rate": str(self._config.sample_rate),
        }
        if self._config.resolved_model == "ink-whisper":
            params["min_volume"] = str(self._config.min_volume)
            params["max_silence_duration_secs"] = str(self._config.max_silence_duration_secs)
        return f"{self._config.base_url}?{urlencode(params)}"

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "cartesia",
            "model": self._config.resolved_model,
            "api_version": self._config.cartesia_version,
            "sdk_version": get_package_version("websockets"),
        }
