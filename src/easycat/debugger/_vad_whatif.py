"""Run voice detection again on the recorded audio of a turn, with another sensitivity."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from easycat._internal.concurrency import shielded_cleanup
from easycat.audio.convert import to_mono_chunk
from easycat.audio.format import AudioChunk
from easycat.debugger._audio import turn_audio
from easycat.debugger._sources import DebuggerSource
from easycat.journal.record_fields import record_data, record_stage
from easycat.providers import close_if_supported

logger = logging.getLogger(__name__)


async def vad_whatif(
    source: DebuggerSource, turn_id: str, *, sensitivity: float
) -> dict[str, Any]:
    """Count how often the caller would have started to speak, and compare with the recording.

    Raises :class:`RuntimeError` when voice detection cannot run on this audio, or not at all.
    """
    from easycat.events import VADStartSpeaking
    from easycat.vad.factory import VADConfig, create_vad

    audio = turn_audio(source, turn_id, "vad")
    if audio and (audio.format.sample_width != 2 or audio.format.encoding != "pcm"):
        raise RuntimeError(f"Voice detection needs recorded 16-bit PCM audio, not {audio.format}")
    chunks = [AudioChunk(pcm, audio.format) for pcm in audio.frames] if audio else []
    try:
        provider = create_vad(VADConfig(sensitivity=sensitivity))
    except Exception as exc:
        raise RuntimeError(f"Voice detection is not available: {exc}") from exc

    starts = 0
    try:
        for chunk in chunks:
            # A live session converts to mono as well.
            async for event in provider.process(to_mono_chunk(chunk)):
                starts += isinstance(event, VADStartSpeaking)
    finally:
        await _close(provider)
    recorded = _recorded_starts(source.records(), turn_id)
    return {
        "threshold": sensitivity,
        "baseline_starts": recorded,
        "whatif_starts": starts,
        "false_trigger_delta": starts - recorded,
    }


async def _close(provider: Any) -> None:
    """Close the provider, also when the request is cancelled while that runs."""
    settlement = await shielded_cleanup(lambda: close_if_supported(provider))
    if settlement.error is not None:
        logger.debug("Failed to close the VAD of a what-if run", exc_info=settlement.error)
    if settlement.cancellation_requests:
        raise asyncio.CancelledError


def _recorded_starts(records: list[dict[str, Any]], turn_id: str) -> int:
    """Return how often the session itself heard the caller start to speak."""
    count = 0
    for record in records:
        if (
            record.get("turn_id") == turn_id
            and record.get("name") == "stage_complete"
            and record_stage(record) == "vad"
        ):
            events = record_data(record).get("events") or []
            count += sum(
                isinstance(e, dict) and e.get("type") == "VADStartSpeaking" for e in events
            )
    return count
