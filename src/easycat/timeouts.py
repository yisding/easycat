"""How long a session waits for the STT, the agent and the first audio of the TTS."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from easycat._internal.numeric import require_finite_positive_float
from easycat.errors import EasyCatError
from easycat.events import TTSEvent, TTSEventType

logger = logging.getLogger(__name__)


class _TTSFirstByteDeadlineExceeded(TimeoutError):
    """The deadline of :func:`with_tts_timeout`, not a timeout of the provider."""


def resolve_provider_name(provider: Any, fallback: str) -> str:
    """Return the name in the provider's optional ``version_info()``, or *fallback*."""
    version_info = getattr(provider, "version_info", None)
    if callable(version_info):
        try:
            name = version_info().get("provider")
        except Exception:  # noqa: BLE001 intentional boundary or best-effort cleanup
            name = None
        if name and name != "unknown":
            return name
    return fallback


# ── Timeout error types ────────────────────────────────────────────


class STTTimeoutError(EasyCatError):
    """STT provider did not produce a transcript within the timeout."""

    code = "EASYCAT_E301"

    def __init__(self, provider_name: str, timeout: float) -> None:
        self.provider_name = provider_name
        self.timeout = timeout
        super().__init__(
            self.code,
            f"STT provider '{provider_name}' timed out after {timeout:.1f}s",
            provider=provider_name,
            timeout=timeout,
        )


class AgentTimeoutError(EasyCatError):
    """Agent did not respond within the timeout."""

    code = "EASYCAT_E302"

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        super().__init__(self.code, f"Agent timed out after {timeout:.1f}s", timeout=timeout)


class TTSTimeoutError(EasyCatError):
    """TTS provider did not produce audio within the timeout."""

    code = "EASYCAT_E303"

    def __init__(self, provider_name: str, timeout: float) -> None:
        self.provider_name = provider_name
        self.timeout = timeout
        super().__init__(
            self.code,
            f"TTS provider '{provider_name}' timed out after {timeout:.1f}s",
            provider=provider_name,
            timeout=timeout,
        )


# ── Timeout configuration ─────────────────────────────────────────


@dataclass
class TimeoutConfig:
    """Configurable timeout values for pipeline stages."""

    stt_timeout: float = 10.0  # seconds
    agent_timeout: float = 30.0  # seconds
    tts_first_byte_timeout: float = 5.0  # seconds

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Check the values again: the config is mutable."""
        for name in ("stt_timeout", "agent_timeout", "tts_first_byte_timeout"):
            setattr(self, name, require_finite_positive_float(name, getattr(self, name)))


# ── Timeout-guarded functions ──────────────────────────────────────


async def with_agent_timeout(
    coro: Any,
    *,
    timeout: float,
    event_bus: Any | None = None,
) -> Any:
    """Await *coro*; past *timeout*, emit an ``Error`` and raise ``AgentTimeoutError``."""
    try:
        timeout = require_finite_positive_float("timeout", timeout)
    except ValueError:
        # Close a bare coroutine so it is not left un-awaited. Tasks and
        # futures stay untouched: their owners settle them.
        if inspect.iscoroutine(coro):
            coro.close()
        raise
    timeout_context = asyncio.timeout(timeout)
    try:
        async with timeout_context:
            return await coro
    except TimeoutError:
        # The agent may raise a TimeoutError of its own: that is not this deadline.
        if not timeout_context.expired():
            raise
        err = AgentTimeoutError(timeout)
        logger.warning(str(err))
        if event_bus is not None:
            from easycat.events import Error, ErrorStage

            await event_bus.emit(Error(exception=err, stage=ErrorStage.AGENT))
        raise err from None


async def _next_before_deadline(events_iter: AsyncIterator[TTSEvent], deadline: float) -> TTSEvent:
    """Read one event without extending an absolute event-loop deadline."""
    if deadline <= asyncio.get_running_loop().time():
        raise _TTSFirstByteDeadlineExceeded
    timeout_context = asyncio.timeout_at(deadline)
    try:
        async with timeout_context:
            return await events_iter.__anext__()
    except TimeoutError:
        # The provider may raise a TimeoutError of its own: that is not this deadline.
        if timeout_context.expired():
            raise _TTSFirstByteDeadlineExceeded from None
        raise


async def with_tts_timeout(
    events_iter: AsyncIterator[TTSEvent],
    *,
    timeout: float,
    provider_name: str = "tts",
    event_bus: Any | None = None,
) -> AsyncIterator[TTSEvent]:
    """Pass TTS events through, and time out when the first audio takes too long.

    Marker and empty-audio events pass through, but the deadline stays until audio comes.
    """
    try:
        timeout = require_finite_positive_float("timeout", timeout)
    except ValueError:
        aclose = getattr(events_iter, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await aclose()
        raise
    first_audio_received = False
    timed_out = False
    first_audio_deadline = asyncio.get_running_loop().time() + timeout
    try:
        while True:
            try:
                event = await (
                    events_iter.__anext__()
                    if first_audio_received
                    else _next_before_deadline(events_iter, first_audio_deadline)
                )
                first_audio_received = first_audio_received or _is_first_audio(event)
                yield event
            except StopAsyncIteration:
                return
            except _TTSFirstByteDeadlineExceeded:
                timed_out = True
                break
    finally:
        # Close the provider's stream now, not when it is garbage collected.
        aclose = getattr(events_iter, "aclose", None)
        if callable(aclose):
            with contextlib.suppress(Exception):
                await aclose()
        if timed_out:
            err = TTSTimeoutError(provider_name, timeout)
            logger.warning(str(err))
            if event_bus is not None:
                from easycat.events import Error, ErrorStage

                await event_bus.emit(
                    Error(exception=err, stage=ErrorStage.TTS, provider=provider_name)
                )
    if timed_out:
        raise TTSTimeoutError(provider_name, timeout)


def _is_first_audio(event: TTSEvent) -> bool:
    return event.type is TTSEventType.AUDIO and event.audio is not None and bool(event.audio.data)
