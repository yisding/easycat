"""Text-to-speech over HTTP: one request per utterance, with streamed audio."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable, AsyncIterator
from typing import Any

import httpx

from easycat._internal.extras import get_package_version
from easycat._internal.provider_errors import ProviderErrorEmitter
from easycat.audio.format import AudioFormat
from easycat.events import ErrorStage, TTSEvent
from easycat.tts.base import TTSBase
from easycat.tts.input import TTSInput, coerce_tts_input

logger = logging.getLogger(__name__)

# 20 ms at 24 kHz, so that speech starts early, and then 100 ms per chunk.
FIRST_AUDIO_CHUNK_BYTES = 960
STEADY_AUDIO_CHUNK_BYTES = 4800


async def _cut_audio(source: AsyncIterable[bytes]) -> AsyncIterator[bytes]:
    """Cut the response body into one short chunk and then longer ones."""
    pending = bytearray()
    size = FIRST_AUDIO_CHUNK_BYTES
    async for data in source:
        pending += data
        while len(pending) >= size:
            yield bytes(pending[:size])
            del pending[:size]
            size = STEADY_AUDIO_CHUNK_BYTES
    if pending:
        yield bytes(pending)


class _HTTPTTSBase(ProviderErrorEmitter, TTSBase):
    """A TTS provider with an HTTP API that answers with raw PCM16 audio.

    A subclass names its API in the constructor and describes one request in
    :meth:`_speech_request`.
    """

    _error_stage = ErrorStage.TTS
    # Human-readable name for log lines.
    _provider_log_label: str = "TTS"

    def __init__(
        self,
        config: Any,
        *,
        base_url: str,
        headers: dict[str, str],
        source_format: AudioFormat,
        warmup_path: str,
        warmup_timeout_s: float = 5.0,
    ) -> None:
        super().__init__(output_format=config.output_format)
        self._config = config
        self._source_format = source_format
        self._warmup_path = warmup_path
        self._warmup_timeout_s = warmup_timeout_s
        self._client = httpx.AsyncClient(
            base_url=base_url, headers=headers, timeout=httpx.Timeout(30.0, connect=10.0)
        )
        self._response: httpx.Response | None = None
        self._stopping = False
        self._init_emit_tasks()

    def _speech_request(self, text: str) -> dict[str, Any]:
        """Return the ``url``, ``json`` and ``params`` of the POST that speaks *text*."""
        raise NotImplementedError

    async def warmup(self) -> None:
        """Open the connection with a small, free request, before the first reply.

        A failure is only logged, because the first utterance connects again.
        """
        try:
            async with asyncio.timeout(self._warmup_timeout_s):
                await self._client.get(self._warmup_path)
        except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            logger.debug("%s TTS warmup skipped: %s", self._provider_log_label, exc)

    async def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        """Speak *payload*, and yield the audio while the response comes in."""
        self._start_synthesis()
        self._stopping = False
        request = self._speech_request(coerce_tts_input(payload).text)
        try:
            async with self._client.stream("POST", **request) as response:
                self._response = response
                if not response.is_success:
                    # The error report below needs the body, and a streamed response has
                    # none until it is read.
                    await response.aread()
                response.raise_for_status()
                if self._interrupted:
                    return
                async for data in _cut_audio(response.aiter_bytes()):
                    event = self._make_audio_event(data, self._source_format)
                    if event is not None and not self._interrupted:
                        yield event
            tail = self._finish_audio_event()
            if tail is not None:
                yield tail
        except (httpx.HTTPError, httpx.StreamError) as exc:
            if not self._interrupted:
                self._report_failure(exc)
                raise
            # stop() and cancel() close the response, so its pending read fails.
            logger.debug("%s TTS response closed: %s", self._provider_log_label, exc)
        finally:
            self._response = None
            self._end_synthesis()

    @property
    def _interrupted(self) -> bool:
        return self._cancelled or self._stopping

    def _report_failure(self, exc: Exception) -> None:
        context: dict[str, Any] = {}
        if isinstance(exc, httpx.HTTPStatusError):
            context = {"http_status": exc.response.status_code, "body": exc.response.text[:400]}
        logger.error("%s TTS failed: %s %s", self._provider_log_label, exc, context)
        self._emit_provider_error(exc, **context)

    async def stop(self) -> None:
        """End the current utterance without an error."""
        await super().stop()
        self._stopping = True
        await self._close_response()

    async def cancel(self) -> None:
        """End the current utterance now and drop its audio."""
        await super().cancel()
        await self._close_response()

    async def _close_response(self) -> None:
        response, self._response = self._response, None
        if response is not None:
            await response.aclose()

    async def close(self) -> None:
        """Close the HTTP client, and wait until the reported errors are out."""
        await self._client.aclose()
        await self._drain_emit_tasks()

    def version_info(self) -> dict[str, str]:
        return {
            "provider": self._provider_error_name,
            "model": self._config.model,
            "api_version": "v1",
            "sdk_version": get_package_version("httpx"),
        }
