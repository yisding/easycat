"""Echo-cancellation diagnostics and the VAD what-if rerun."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from easycat._audio_utils import to_mono_chunk
from easycat._concurrency import shielded_cleanup
from easycat.audio_format import AudioChunk, AudioFormat
from easycat.debugger._aec_diagnostics import (
    _aec_diagnostics_for_turn,
    _vad_baseline_start_count,
    _vad_whatif_frames,
)
from easycat.debugger._audio import _safe_audio_format_from_metadata
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import DebuggerSource
from easycat.runtime.capabilities import close_if_supported

logger = logging.getLogger(__name__)


async def _close_vad_provider_owned(provider: Any) -> None:
    """Close one debugger-only VAD provider despite repeated caller cancellation."""
    settlement = await shielded_cleanup(lambda: close_if_supported(provider))
    if settlement.cancellation_requests:
        cancellation = asyncio.CancelledError()
        if settlement.error is not None:
            raise cancellation from settlement.error
        raise cancellation
    if isinstance(settlement.error, asyncio.CancelledError):
        raise RuntimeError(  # noqa: TRY004 domain-specific validation error
            "Debugger VAD provider cleanup was interrupted"
        ) from settlement.error
    if settlement.error is not None:
        raise settlement.error


async def _vad_whatif_for_turn(
    source: DebuggerSource, turn_id: str, *, threshold: float
) -> dict[str, Any]:
    """Re-run VAD over a turn's captured input at an alternate sensitivity.

    ``threshold`` is the alternate VAD *sensitivity* (0..1, higher = more
    sensitive).  Returns ``{"threshold", "baseline_starts", "whatif_starts",
    "false_trigger_delta"}``.  Raises :class:`RuntimeError` when the VAD
    provider cannot be imported (the handler maps it to a 422 degrade).
    """
    from easycat.events import VADStartSpeaking
    from easycat.vad.factory import VADConfig, create_vad

    records = source.records()
    baseline = _vad_baseline_start_count(records, turn_id)
    blobs = _vad_whatif_frames(source, turn_id)

    try:
        provider = create_vad(VADConfig(sensitivity=threshold))
    except Exception as exc:
        raise RuntimeError(f"VAD provider unavailable: {exc}") from exc

    whatif_starts = 0
    try:
        for blob, metadata in blobs:
            fmt = _safe_audio_format_from_metadata(metadata)
            encoding = metadata.get("encoding", "pcm")
            if encoding != "pcm" or fmt["sample_width"] != 2:
                raise RuntimeError(
                    "VAD what-if requires captured PCM16 audio "
                    f"(got encoding={encoding!r}, sample_width={fmt['sample_width']!r})"
                )
            chunk = AudioChunk(
                data=blob,
                format=AudioFormat(
                    sample_rate=fmt["sample_rate"],
                    channels=fmt["channels"],
                    sample_width=fmt["sample_width"],
                    encoding=encoding,
                ),
            )
            if chunk.format.channels > 1:
                chunk = to_mono_chunk(chunk)
            async for event in provider.process(chunk):
                if isinstance(event, VADStartSpeaking):
                    whatif_starts += 1
    finally:
        try:
            await _close_vad_provider_owned(provider)
        except Exception:
            logger.debug("Failed to close debugger VAD what-if provider", exc_info=True)
    return {
        "threshold": threshold,
        "baseline_starts": baseline,
        "whatif_starts": whatif_starts,
        "false_trigger_delta": whatif_starts - baseline,
    }


class AecRoutes(RouteGroup):
    def route_table(self) -> list[Any]:
        return [
            self.web.get("/api/aec/{turn}", self.diagnostics),
            self.web.post("/api/aec/{turn}/vad-whatif", self.vad_whatif),
        ]

    async def diagnostics(self, request: Any) -> Any:
        """AEC diagnostics for one turn: ERLE, double-talk, self-echo, tracks.

        Reads the aligned mic-in / reference / post-AEC tracks from the journal
        and derives the echo-cancellation health metrics.  ``has_reference`` is
        ``False`` (with empty diagnostics) when AEC was disabled or no reference
        frames were captured, rather than 404'ing — the SPA always gets a
        well-formed shape.
        """
        turn_id = self._turn_id(request)
        try:
            payload = _aec_diagnostics_for_turn(self.source, turn_id)
        except MemoryError:
            logger.exception("AEC diagnostics exceeded available memory")
            return self._error(
                "AEC_DIAGNOSTICS_TOO_LARGE", "AEC diagnostics too large", status=413
            )
        return self.web.json_response(payload)

    async def vad_whatif(self, request: Any) -> Any:
        """Re-run VAD at an alternate sensitivity over a turn's captured input.

        Bundle-only (mirrors replay's ``supports_replay`` 405 for live sources):
        the captured ``stage_start`` input refs only exist on a settled bundle.
        ``origin_guard`` already enforces JSON content-type + a present Origin
        on this POST.  A missing VAD provider degrades to 422 rather than 500.
        """
        if self.source.is_live:
            return self.web.Response(
                status=405, text="vad-whatif is only supported for bundle sources"
            )
        turn_id = self._turn_id(request)
        raw = request.query.get("threshold")
        try:
            threshold = float(raw) if raw is not None else 0.5
        except (TypeError, ValueError):
            return self._bad_request("threshold must be a number")
        if not (0.0 <= threshold <= 1.0):
            return self._bad_request("threshold must be between 0 and 1")
        try:
            result = await _vad_whatif_for_turn(self.source, turn_id, threshold=threshold)
        except RuntimeError as exc:
            return self._error("VAD_UNAVAILABLE", str(exc), status=422)
        return self.web.json_response(result)
