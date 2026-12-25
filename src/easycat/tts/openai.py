"""OpenAI text-to-speech."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from easycat._internal.numeric import is_finite_number
from easycat.audio.format import PCM16_MONO_24K, AudioFormat
from easycat.tts._http_base import _HTTPTTSBase


@dataclass
class OpenAITTSConfig:
    """Settings for OpenAI's text-to-speech."""

    api_key: str = field(default="", repr=False)
    model: str = "gpt-4o-mini-tts"
    voice: str = "alloy"
    speed: float = 1.0
    base_url: str = "https://api.openai.com/v1"
    output_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_24K)
    # The session puts its own bus here, so that failures reach the journal.
    event_bus: object | None = None

    def __post_init__(self) -> None:
        if not is_finite_number(self.speed) or not 0.25 <= self.speed <= 4.0:
            raise ValueError(f"OpenAI TTS speed must be in [0.25, 4.0], got {self.speed!r}")

    def with_output_format(self, target: AudioFormat) -> OpenAITTSConfig:
        """Emit ``target`` unless an output format was already chosen."""
        if self.output_format != PCM16_MONO_24K:
            return self
        return replace(self, output_format=target)


class OpenAITTS(_HTTPTTSBase):
    """Speaks with OpenAI's ``/audio/speech`` endpoint, which returns PCM16 at 24 kHz."""

    _provider_error_name = "openai"
    _provider_log_label = "OpenAI"

    def __init__(self, config: OpenAITTSConfig) -> None:
        super().__init__(
            config,
            base_url=config.base_url,
            headers={"Authorization": f"Bearer {config.api_key}"},
            source_format=PCM16_MONO_24K,
            warmup_path="/models",
        )

    def _speech_request(self, text: str) -> dict[str, Any]:
        return {
            "url": "/audio/speech",
            "json": {
                "model": self._config.model,
                "input": text,
                "voice": self._config.voice,
                "speed": self._config.speed,
                "response_format": "pcm",
            },
        }
