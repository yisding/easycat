"""OpenAI STT provider — streaming transcription via Audio API."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import httpx

from easycat._internal.extras import get_package_version
from easycat._internal.numeric import require_positive_int, require_positive_number
from easycat._internal.provider_errors import ProviderErrorEmitter
from easycat.audio.convert import pcm_to_wav
from easycat.audio.format import AudioChunk, AudioFormat
from easycat.events import ErrorStage, STTEvent, STTEventType
from easycat.stt.base import STTBase

logger = logging.getLogger(__name__)


class OpenAISTTStreamLimitError(RuntimeError):
    """Raised when an OpenAI STT streaming response exceeds configured limits."""


@dataclass
class OpenAISTTConfig:
    """Settings for OpenAI's speech-to-text over HTTP.

    ``max_retries`` counts all attempts. The first one always runs, also with 0.
    """

    api_key: str = field(default="", repr=False)
    model: str = "gpt-4o-transcribe"
    language: str | None = None
    prompt: str | None = None
    base_url: str = "https://api.openai.com/v1"
    max_retries: int = 3
    timeout: float = 30.0
    # A turn that grows over the buffer or duration limit is transcribed in parts. ``None``
    # is no limit.
    max_audio_chunk_bytes: int | None = 1024 * 1024
    max_audio_buffer_bytes: int | None = 25 * 1024 * 1024
    max_audio_duration_ms: float | None = 5 * 60 * 1000.0
    stream_timeout: float | None = None
    max_stream_events: int = 1_000
    max_stream_line_bytes: int = 65_536
    max_stream_total_bytes: int = 8_388_608
    max_transcript_chars: int = 131_072
    max_partial_events: int = 1_000
    # Optional HTTP client override for testing
    http_client: httpx.AsyncClient | None = field(default=None, repr=False)
    # Optional EventBus for provider-error observability.
    event_bus: object | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self.max_retries < 0:
            raise ValueError(
                "OpenAISTTConfig.max_retries must be >= 0 "
                f"(got {self.max_retries}); it is the total attempt count, "
                "where 0 is clamped to a single attempt"
            )
        require_positive_number("OpenAISTTConfig.timeout", self.timeout)
        for name in ("max_audio_duration_ms", "stream_timeout"):
            if getattr(self, name) is not None:
                require_positive_number(f"OpenAISTTConfig.{name}", getattr(self, name))
        for name in ("max_audio_chunk_bytes", "max_audio_buffer_bytes"):
            if getattr(self, name) is not None:
                require_positive_int(f"OpenAISTTConfig.{name}", getattr(self, name))
        for name in (
            "max_stream_events",
            "max_stream_line_bytes",
            "max_stream_total_bytes",
            "max_transcript_chars",
            "max_partial_events",
        ):
            require_positive_int(f"OpenAISTTConfig.{name}", getattr(self, name))


class OpenAISTT(ProviderErrorEmitter, STTBase):
    """Speech-to-text with OpenAI's Audio API, one request per turn.

    The audio of a turn is kept until the turn ends, and then goes out as one WAV file.
    The transcript comes back in pieces, which become partials, and then the final.
    """

    _error_stage = ErrorStage.STT
    _provider_error_name = "openai"

    def __init__(self, config: OpenAISTTConfig) -> None:
        super().__init__()
        self._config = config
        self._buffer = bytearray()
        self._audio_format: AudioFormat | None = None
        self._init_emit_tasks()

    async def _on_start(self) -> None:
        self._buffer.clear()
        self._audio_format = None

    async def _on_audio(self, chunk: AudioChunk) -> None:
        # One WAV header describes the whole turn, so another format would change the pitch.
        if self._audio_format not in (None, chunk.format):
            raise ValueError(
                "OpenAI STT received a mid-stream audio format change "
                f"({self._audio_format} -> {chunk.format}); every chunk of a turn needs the "
                "same format"
            )
        limit = self._config.max_audio_chunk_bytes
        if limit is not None and len(chunk.data) > limit:
            raise ValueError(
                f"OpenAI STT audio chunk exceeds the configured limit "
                f"({len(chunk.data)} > {limit} bytes)"
            )
        self._audio_format = chunk.format
        if not self._fits_in_buffer(chunk):
            logger.info("OpenAI STT: the turn reached the audio limit, so transcribe it in parts")
            await self._flush_buffer()
            if not self._fits_in_buffer(chunk):
                logger.warning("OpenAI STT dropped a chunk that is over the audio limit by itself")
                return
        self._buffer.extend(chunk.data)

    def _fits_in_buffer(self, chunk: AudioChunk) -> bool:
        size = len(self._buffer) + len(chunk.data)
        max_bytes = self._config.max_audio_buffer_bytes
        if max_bytes is not None and size > max_bytes:
            return False
        max_ms = self._config.max_audio_duration_ms
        return max_ms is None or size * 1000 <= max_ms * chunk.format.bytes_per_second

    async def _flush_buffer(self) -> None:
        """Transcribe the audio so far, and start over with an empty buffer."""
        if not self._buffer or self._audio_format is None:
            return
        wav_data = pcm_to_wav(bytes(self._buffer), self._audio_format)
        self._buffer.clear()
        await self._transcribe_streaming(wav_data)

    async def _on_end(self) -> None:
        await self._flush_buffer()

    async def _transcribe_streaming(self, wav_data: bytes) -> str:
        """Submit *wav_data* with retries, and return the final transcript."""
        # Client construction stays *inside* the reporting ``try``: a failed
        # ``AsyncClient(...)`` (bad transport/proxy configuration) is a provider
        # failure and must still reach ``_emit_provider_error``.
        owned_client: httpx.AsyncClient | None = None
        try:
            if self._config.http_client is not None:
                client = self._config.http_client
            else:
                # One client for all attempts: a per-attempt client would pay a
                # fresh DNS+TCP+TLS handshake on every retry, exactly when the
                # provider is already slow or rate-limited (matches the
                # ElevenLabs provider).
                client = owned_client = httpx.AsyncClient(timeout=self._config.timeout)
            return await self._transcribe_with_retries(wav_data, client)
        except Exception as exc:
            context: dict[str, object] = {}
            if isinstance(exc, httpx.HTTPStatusError):
                context["http_status"] = exc.response.status_code
            self._emit_provider_error(exc, **context)
            raise
        finally:
            if owned_client is not None:
                await owned_client.aclose()

    async def _transcribe_with_retries(self, wav_data: bytes, client: httpx.AsyncClient) -> str:
        """Try again after a rate limit or a network failure, and wait longer each time."""
        attempts = max(1, self._config.max_retries)
        attempt = 1
        while True:
            try:
                return await self._attempt_streaming_transcription(wav_data, client)
            except (httpx.HTTPStatusError, httpx.TransportError) as exc:
                refused = (
                    isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code != 429
                )
                if refused or attempt == attempts:
                    raise
                logger.warning(
                    "OpenAI STT request failed (attempt %d/%d): %s", attempt, attempts, exc
                )
            await asyncio.sleep(2 ** (attempt - 1))
            attempt += 1

    def _request_form_data(self) -> dict[str, str]:
        """Multipart form fields for the streaming transcription request."""
        data: dict[str, str] = {"model": self._config.model}
        if self._config.language:
            data["language"] = self._config.language
        if self._config.prompt:
            data["prompt"] = self._config.prompt
        data["stream"] = "true"
        return data

    async def _attempt_streaming_transcription(
        self,
        wav_data: bytes,
        client: httpx.AsyncClient,
    ) -> str:
        """Run one streaming transcription attempt and emit its events.

        Events are buffered in the parser for the whole attempt so a
        mid-stream retry does not replay duplicate PARTIAL/FINAL events
        onto the queue — they are only flushed once the attempt completes
        successfully.  ``client`` is owned by the caller and shared across
        retries so a retry reuses the established connection.
        """
        url = f"{self._config.base_url}/audio/transcriptions"
        headers = {"Authorization": f"Bearer {self._config.api_key}"}
        async with client.stream(
            "POST",
            url,
            headers=headers,
            files={"file": ("audio.wav", wav_data, "audio/wav")},
            data=self._request_form_data(),
        ) as response:
            response.raise_for_status()
            parser = _TranscriptStreamParser(self._config)
            stream_timeout = self._config.stream_timeout or self._config.timeout
            try:
                async with asyncio.timeout(stream_timeout):
                    async for chunk in response.aiter_bytes():
                        if parser.feed(chunk):
                            break
                    parser.finish()
            except TimeoutError as exc:
                raise OpenAISTTStreamLimitError(
                    f"OpenAI STT streaming response exceeded {stream_timeout:.1f}s"
                ) from exc
            for event in parser.pending_events:
                self._emit_event(event)
            return parser.full_text

    @staticmethod
    def _extract_stream_text(payload: str) -> tuple[str | None, bool, bool]:
        """Parse one stream payload into ``(text, is_delta, is_final)``."""
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return None, False, False

        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        if not isinstance(data, dict):
            return None, False, False

        choice_result = OpenAISTT._extract_choice_text(data)
        if choice_result is not None:
            return choice_result
        return OpenAISTT._extract_flat_text(data)

    @staticmethod
    def _extract_choice_text(data: dict) -> tuple[str | None, bool, bool] | None:
        """Handle the chat-completions-shaped ``choices[0]`` payload variant."""
        if not isinstance(data.get("choices"), list):
            return None
        choice = data["choices"][0] if data["choices"] else {}
        if not isinstance(choice, dict):
            return None
        delta = choice.get("delta")
        if isinstance(delta, dict):
            if isinstance(delta.get("text"), str):
                return delta["text"], True, False
            if isinstance(delta.get("content"), str):
                return delta["content"], True, False
        if isinstance(choice.get("text"), str):
            return choice["text"], False, choice.get("finish_reason") is not None
        return None

    @staticmethod
    def _extract_flat_text(data: dict) -> tuple[str | None, bool, bool]:
        """Handle the flat ``delta`` / ``text`` / ``transcript`` payload variants."""
        if isinstance(data.get("delta"), str):
            return data["delta"], True, False
        for key in ("text", "transcript"):
            if isinstance(data.get(key), str):
                is_final = bool(data.get("is_final") or data.get("final"))
                return data[key], False, is_final
        return None, False, False

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "openai",
            "model": self._config.model,
            "api_version": "v1",
            "sdk_version": get_package_version("httpx"),
        }


class _TranscriptStreamParser:
    """Incremental SSE-line parser for one streaming transcription attempt.

    Tracks the byte caps as raw network chunks arrive so an unbounded
    no-newline body is aborted *before* httpx fully materializes it,
    rather than after a whole decoded line is buffered by
    ``aiter_lines()``.  Emitted events are buffered on ``pending_events``
    so the caller can flush them only after the attempt succeeds.
    """

    def __init__(self, config: OpenAISTTConfig) -> None:
        self._config = config
        self._buffer = bytearray()
        self._total_bytes = 0
        self._stream_events = 0
        self._partial_events = 0
        self._done = False
        self._emitted_final = False
        self.full_text = ""
        self.pending_events: list[STTEvent] = []

    def feed(self, chunk: bytes) -> bool:
        """Consume one raw network chunk; return ``True`` when the stream is done."""
        if not chunk:
            return False
        self._total_bytes += len(chunk)
        if self._total_bytes > self._config.max_stream_total_bytes:
            raise OpenAISTTStreamLimitError(
                "OpenAI STT streaming response exceeded "
                f"{self._config.max_stream_total_bytes} total bytes"
            )
        self._buffer.extend(chunk)
        while (newline := self._buffer.find(b"\n")) != -1:
            raw_line = bytes(self._buffer[:newline])
            del self._buffer[: newline + 1]
            if len(raw_line) > self._config.max_stream_line_bytes:
                raise self._line_too_large()
            if self._process_line(raw_line):
                self._done = True
                return True
        # A pending fragment without a newline still counts against the
        # per-line cap so a single gigantic no-newline line is rejected
        # before it grows without bound.
        if len(self._buffer) > self._config.max_stream_line_bytes:
            raise self._line_too_large()
        return False

    def finish(self) -> None:
        """Flush a trailing newline-less final line and ensure a FINAL event."""
        if not self._done and self._buffer:
            if len(self._buffer) > self._config.max_stream_line_bytes:
                raise self._line_too_large()
            self._process_line(bytes(self._buffer))
        if self.full_text and not self._emitted_final:
            self.pending_events.append(STTEvent(type=STTEventType.FINAL, text=self.full_text))
            self._emitted_final = True

    # ── Internals ─────────────────────────────────────────────────

    def _line_too_large(self) -> OpenAISTTStreamLimitError:
        return OpenAISTTStreamLimitError(
            "OpenAI STT streaming response line exceeded "
            f"{self._config.max_stream_line_bytes} bytes"
        )

    def _process_line(self, raw_line: bytes) -> bool:
        """Apply per-event caps; return ``True`` when the stream is done."""
        line = raw_line.decode("utf-8", "replace").strip()
        if not line:
            return False
        self._stream_events += 1
        if self._stream_events > self._config.max_stream_events:
            raise OpenAISTTStreamLimitError(
                f"OpenAI STT streaming response exceeded {self._config.max_stream_events} events"
            )
        payload = line
        if payload.startswith("data:"):
            payload = payload[5:].strip()
        if payload == "[DONE]":
            return True
        text, is_delta, is_final = OpenAISTT._extract_stream_text(payload)
        if not text:
            return False
        next_text = self.full_text + text if is_delta else text
        if len(next_text) > self._config.max_transcript_chars:
            raise OpenAISTTStreamLimitError(
                f"OpenAI STT transcript exceeded {self._config.max_transcript_chars} characters"
            )
        self.full_text = next_text
        self._partial_events += 1
        if self._partial_events > self._config.max_partial_events:
            raise OpenAISTTStreamLimitError(
                "OpenAI STT streaming response exceeded "
                f"{self._config.max_partial_events} partial events"
            )
        self.pending_events.append(STTEvent(type=STTEventType.PARTIAL, text=self.full_text))
        if is_final:
            self.pending_events.append(STTEvent(type=STTEventType.FINAL, text=self.full_text))
            self._emitted_final = True
            return True
        return False
