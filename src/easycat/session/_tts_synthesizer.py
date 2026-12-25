"""Shared TTS synthesis logic for both basic and streaming agent paths.

It runs the provider, puts the audio on the outbound queue, and emits the events.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from easycat.audio.format import AudioChunk
from easycat.audio.queue import BoundedAudioQueue
from easycat.events import EventBus, TTSAudio, TTSEventType, TTSMarkers
from easycat.timeouts import TimeoutConfig, resolve_provider_name, with_tts_timeout
from easycat.tts.input import TTSInput, coerce_tts_input

logger = logging.getLogger(__name__)


@dataclass
class TTSSynthResult:
    """Result from a single TTS synthesis call."""

    audio_produced: bool = False
    first_audio_time: float | None = None
    audio_bytes: int = 0
    completed: bool = True


async def _iter_after_start_barrier(
    stream: AsyncIterator[Any],
    barrier: asyncio.Event | None,
) -> AsyncGenerator[Any, None]:
    """Prefetch one provider event, hold it if requested, then stream directly."""
    try:
        first_event = await anext(stream)
    except StopAsyncIteration:
        return
    if barrier is not None:
        await barrier.wait()
    yield first_event
    async for event in stream:
        yield event


def _with_start_barrier(
    stream: AsyncIterator[Any],
    barrier: asyncio.Event | None,
) -> AsyncIterator[Any]:
    """Keep the established direct iterator path when no barrier is needed."""
    if barrier is None:
        return stream
    return _iter_after_start_barrier(stream, barrier)


class TTSSynthesizer:
    """Encapsulates the TTS iteration loop shared by both agent paths.

    Handles: iterate provider events, check cancellation, emit EasyCat
    events (TTSAudio/TTSMarkers), and queue audio to the outbound queue.
    """

    def __init__(
        self,
        tts: Any,  # TTSProvider (duck-typed)
        event_bus: EventBus,
        outbound_queue: BoundedAudioQueue,
        timeout_config: TimeoutConfig | None = None,
        correlation_ids: Callable[[], tuple[str | None, str | None]] | None = None,
        audio_gate: Callable[[], bool] | None = None,
        direct_first_audio: Callable[[AudioChunk], Awaitable[bool]] | None = None,
    ) -> None:
        self._tts = tts
        self._event_bus = event_bus
        self._outbound_queue = outbound_queue
        self._timeout_config = timeout_config
        self._audio_gate = audio_gate
        self._correlation_ids = correlation_ids
        self._direct_first_audio = direct_first_audio
        self._stage: Any = None
        self._run_ctx_getter: Callable[[], Any] | None = None
        self._turn_getter: Callable[[], Any] | None = None

    def bind_stage(
        self,
        stage: Any,
        *,
        run_ctx_getter: Callable[[], Any],
        turn_getter: Callable[[], Any],
    ) -> None:
        """Run the provider through a :class:`TTSStage`, which journals it."""
        self._stage = stage
        self._run_ctx_getter = run_ctx_getter
        self._turn_getter = turn_getter

    async def _send_or_queue_audio(self, chunk: AudioChunk, *, first_audio: bool) -> None:
        if (
            first_audio
            and self._direct_first_audio is not None
            and await self._direct_first_audio(chunk)
        ):
            return
        await self._outbound_queue.put(chunk)

    async def synthesize(
        self,
        payload: TTSInput | str,
        token: Any | None,
        *,
        is_active: Callable[[], bool] | None = None,
        bypass_gate: bool = False,
        start_barrier: asyncio.Event | None = None,
        progress: TTSSynthResult | None = None,
    ) -> TTSSynthResult:
        """Speak ``payload`` until it is done, ``token`` is cancelled or ``is_active`` says no.

        ``start_barrier`` holds back the events and the audio, but not the request
        to the provider. ``progress`` is filled in on the way and returned, so that
        a caller who cancels this can see how far it came. Whatever the provider
        raises goes to the caller.
        """
        result = progress if progress is not None else TTSSynthResult()
        # Snapshot the gate state at the start of synthesis.
        gated_at_start = not bypass_gate and bool(self._audio_gate and self._audio_gate())

        coerced = coerce_tts_input(payload)
        if (
            self._stage is not None
            and self._run_ctx_getter is not None
            and self._turn_getter is not None
        ):
            tts_iter = await self._stage.execute(
                coerced, self._run_ctx_getter(), self._turn_getter()
            )
        else:
            tts_iter = self._tts.synthesize(coerced)
        if self._timeout_config and self._timeout_config.tts_first_byte_timeout:
            tts_iter = with_tts_timeout(
                tts_iter,
                timeout=self._timeout_config.tts_first_byte_timeout,
                provider_name=resolve_provider_name(self._tts, "tts"),
                event_bus=self._event_bus,
            )

        # Close the provider's stream now when the loop breaks, not at some later GC.
        async with contextlib.aclosing(tts_iter) as tts_stream:
            async for tts_event in _with_start_barrier(tts_stream, start_barrier):
                if token and token.is_cancelled:
                    result.completed = False
                    break
                if is_active and not is_active():
                    result.completed = False
                    break

                if tts_event.type == TTSEventType.AUDIO and tts_event.audio:
                    first_audio = not result.audio_produced
                    result.audio_bytes += len(tts_event.audio.data)
                    session_id, turn_id = (
                        self._correlation_ids() if self._correlation_ids else (None, None)
                    )
                    await self._event_bus.emit(
                        TTSAudio(
                            chunk=tts_event.audio,
                            session_id=session_id,
                            turn_id=turn_id,
                            bypass_gate=bypass_gate,
                        )
                    )
                    if not result.audio_produced:
                        result.audio_produced = True
                        result.first_audio_time = time.monotonic()
                    if not gated_at_start and (
                        bypass_gate or not (self._audio_gate and self._audio_gate())
                    ):
                        await self._send_or_queue_audio(
                            tts_event.audio,
                            first_audio=first_audio,
                        )

                elif tts_event.type == TTSEventType.MARKERS and tts_event.markers:
                    session_id, turn_id = (
                        self._correlation_ids() if self._correlation_ids else (None, None)
                    )
                    await self._event_bus.emit(
                        TTSMarkers(
                            markers=tts_event.markers, session_id=session_id, turn_id=turn_id
                        )
                    )

        return result

    async def cancel(self) -> None:
        """Cancel the TTS provider."""
        try:
            await self._tts.cancel()
        except Exception:
            logger.debug("TTS provider cancel raised", exc_info=True)
