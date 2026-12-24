"""Per-turn audio for the debugger: WAV downloads and waveform images."""

from __future__ import annotations

import logging
from typing import Any

from easycat.bundles.pcm import full_scale as _full_scale
from easycat.bundles.pcm import is_supported_width as _is_supported_width
from easycat.debugger._audio import (
    _coerce_frames_to_format,
    _safe_audio_format_from_metadata,
    _wav_header,
)
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import DebuggerSource
from easycat.debugger._waveform import decode_pcm_peaks, encode_peaks_png
from easycat.journal.record_fields import record_sequence
from easycat.journal.records import AEC_REFERENCE_FRAME_NAME

logger = logging.getLogger(__name__)

# Audio-track selectors for ``/api/audio/concat`` and ``/api/audio/waveform``.
# ``tts`` stitches the bot's synthesized output (``tts_frame``/``output_ref``);
# ``mic`` stitches the caller's captured input (the STT stage's
# ``stage_start``/``input_ref``); ``reference`` stitches the AEC far-end
# reference (the bot playback fed to the echo canceller, journaled as
# ``aec_reference_frame``/``output_ref``) so the AEC view can draw it as the
# third aligned waveform strip alongside mic-in and post-AEC.
_AUDIO_TRACK_TTS = "tts"
_AUDIO_TRACK_MIC = "mic"
_AUDIO_TRACK_REFERENCE = "reference"
_VALID_AUDIO_TRACKS = frozenset({_AUDIO_TRACK_TTS, _AUDIO_TRACK_MIC, _AUDIO_TRACK_REFERENCE})

# Rendering needs one contiguous PCM blob for peak decoding.  Bound that
# waveform-only allocation independently from the streaming concat route,
# which can safely backpressure arbitrarily long audio without joining it.
_WAVEFORM_MAX_PCM_BYTES = 32 * 1024 * 1024


class _WaveformAudioTooLarge(ValueError):
    """Raised before waveform PCM would exceed its in-memory budget."""


def _track_ref(record: dict[str, Any], data: dict[str, Any], track: str) -> Any:
    """Return the artifact ref *record* contributes to *track*, if any."""
    name = record.get("name")
    if track == _AUDIO_TRACK_TTS:
        return record.get("output_ref") if name == "tts_frame" else None
    if track == _AUDIO_TRACK_REFERENCE:
        return record.get("output_ref") if name == AEC_REFERENCE_FRAME_NAME else None
    if name == "stage_start" and data.get("stage") == "stt":
        return record.get("input_ref")
    return None


def _collect_audio_frames(
    source: DebuggerSource,
    turn_id: str,
    *,
    track: str,
    max_total_bytes: int | None = None,
) -> tuple[list[bytes], dict[str, int]]:
    """Return ``(pcm_blobs_in_order, format)`` for one turn's audio frames.

    ``track == "tts"`` stitches the bot's synthesized output: ``tts_frame``
    records carrying an ``output_ref`` artifact, ordered by sequence, and the
    format is reconciled *strictly* (a mismatch raises :class:`ValueError`).

    ``track == "mic"`` stitches the caller's captured input: the STT stage's
    ``stage_start`` records (``data.stage == "stt"``) carrying an
    ``input_ref`` artifact, ordered by sequence.  The format is reconciled
    *leniently* — mismatched blobs are best-effort converted or skipped so a
    ragged caller capture never aborts the response.

    ``track == "reference"`` stitches the AEC far-end reference: the bot
    playback fed to the echo canceller, journaled as ``aec_reference_frame``
    records carrying an ``output_ref`` artifact, ordered by sequence.  It is
    reconciled *leniently* (like ``mic``) so a ragged reference capture never
    aborts the AEC waveform strip.

    Streaming concat reads this and writes the WAV header up-front, then
    pushes each PCM blob to the response without buffering the whole stream in
    memory.
    """
    frames: list[tuple[int, bytes, dict[str, Any]]] = []
    raw_bytes = 0
    for r in source.records():
        if r.get("turn_id") != turn_id:
            continue
        data = r.get("data") or {}
        if not isinstance(data, dict):
            continue
        ref = _track_ref(r, data, track)
        if not ref:
            continue
        blob = source.artifact(ref)
        if blob is None:
            continue
        seq = record_sequence(r)
        if seq is None:
            continue
        raw_bytes += len(blob)
        if max_total_bytes is not None and raw_bytes > max_total_bytes:
            raise _WaveformAudioTooLarge(f"waveform PCM exceeds {max_total_bytes} byte limit")
        frames.append((seq, blob, data))

    if not frames:
        return [], {}

    frames.sort(key=lambda item: item[0])
    fmt0 = frames[0][2]
    fmt = _safe_audio_format_from_metadata(fmt0)
    blobs, _dropped = _coerce_frames_to_format(frames, fmt, strict=track == _AUDIO_TRACK_TTS)
    if max_total_bytes is not None and sum(len(blob) for blob in blobs) > max_total_bytes:
        raise _WaveformAudioTooLarge(f"waveform PCM exceeds {max_total_bytes} byte limit")
    return blobs, fmt


def _collect_concat_pcm(
    source: DebuggerSource, turn_id: str, *, track: str
) -> tuple[bytes, dict[str, int]]:
    """Return one turn's audio as a single ``(raw_pcm, format)`` blob.

    Reuses :func:`_collect_audio_frames` and joins the per-frame blobs so
    the waveform endpoint can decode peaks without rebuilding a WAV.  The
    TTS track raises ``ValueError`` on inconsistent PCM formats; the mic and
    reference tracks are lenient (mismatched frames are dropped upstream).
    """
    frames, fmt = _collect_audio_frames(
        source,
        turn_id,
        track=track,
        max_total_bytes=_WAVEFORM_MAX_PCM_BYTES,
    )
    return b"".join(frames), fmt


class AudioRoutes(RouteGroup):
    def route_table(self) -> list[Any]:
        return [
            self.web.get("/api/audio/concat/{turn}", self.audio_concat),
            self.web.get("/api/audio/waveform/{turn}", self.audio_waveform),
        ]

    def _track(self, request: Any) -> str:
        """Return the validated ``?track=`` selector, or answer 400."""
        track = request.query.get("track", _AUDIO_TRACK_TTS)
        if track not in _VALID_AUDIO_TRACKS:
            raise self.web.HTTPBadRequest(
                text=f"invalid track; expected one of {sorted(_VALID_AUDIO_TRACKS)}"
            )
        return track

    def _unsupported_format(self, purpose: str, fmt: dict[str, int]) -> Any:
        return self.web.json_response(
            {
                "unsupported": True,
                "reason": (
                    f"unsupported audio format for {purpose}: "
                    f"sample_width={fmt.get('sample_width')} "
                    "(8-bit/mu-law telephony audio is not decodable here)"
                ),
                "format": fmt,
            },
            status=415,
        )

    async def audio_concat(self, request: Any) -> Any:
        turn_id = self._turn_id(request)
        track = self._track(request)
        try:
            frames, fmt = _collect_audio_frames(self.source, turn_id, track=track)
        except ValueError as exc:
            # Only the strict TTS track raises; the mic track skips mismatched
            # blobs instead, so a 409 here always means a bot-output format
            # clash that we refuse to silently splice.
            logger.warning("Cannot assemble %s audio for %s: %s", track, turn_id, exc)
            return self.web.Response(status=409, text="cannot assemble audio for this turn")
        if not frames:
            return self.web.Response(status=404, text=f"no {track} frames for turn")
        # 8-bit mu-law telephony (sample_width == 1) can't be losslessly
        # wrapped as linear PCM WAV here — decoding it as int8 would emit
        # garbage.  Surface a clear unsupported result instead.
        if not _is_supported_width(fmt.get("sample_width", 2)):
            return self._unsupported_format("concat", fmt)
        # Stream the WAV out incrementally.  Whole-file response would
        # buffer tens of MB for long turns; StreamResponse lets aiohttp
        # backpressure the client and avoids the heap spike.
        pcm_total = sum(len(blob) for blob in frames)
        header = _wav_header(
            sample_rate=fmt["sample_rate"],
            channels=fmt["channels"],
            sample_width=fmt["sample_width"],
            data_size=pcm_total,
        )
        response = self.web.StreamResponse(
            headers={
                "Content-Type": "audio/wav",
                "Content-Length": str(len(header) + pcm_total),
            }
        )
        await response.prepare(request)
        await response.write(header)
        for blob in frames:
            await response.write(blob)
        await response.write_eof()
        return response

    async def audio_waveform(self, request: Any) -> Any:
        """Render one turn's audio as a greyscale waveform PNG.

        Cheap ``<img>`` source for the Live waveform strip — the SPA Canvas
        path decodes the WAV itself, but the Live view shares one strip per
        turn and an ``<img>`` is far lighter than per-pixel JS.
        """
        turn_id = self._turn_id(request)
        track = self._track(request)

        def _bounded(name: str, default: int, hi: int) -> int:
            try:
                value = int(request.query.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(1, min(hi, value))

        width = _bounded("w", 600, 2000)
        height = _bounded("h", 80, 400)
        try:
            pcm, fmt = _collect_concat_pcm(self.source, turn_id, track=track)
        except _WaveformAudioTooLarge as exc:
            logger.warning("Cannot render %s waveform for %s: %s", track, turn_id, exc)
            return self._error(
                "WAVEFORM_AUDIO_TOO_LARGE",
                "Waveform audio exceeds the in-memory rendering limit",
                status=413,
                max_pcm_bytes=_WAVEFORM_MAX_PCM_BYTES,
            )
        except ValueError as exc:
            logger.warning("Cannot render %s waveform for %s: %s", track, turn_id, exc)
            return self.web.Response(status=409, text="cannot assemble audio for this turn")
        if not pcm:
            return self.web.Response(status=404, text=f"no {track} frames for turn")
        sample_width = int(fmt.get("sample_width", 2) or 2)
        # 8-bit mu-law (sample_width == 1) decodes to nothing in the shared PCM
        # decoder; rather than paint a misleading flat/garbage strip, return a
        # clear unsupported result so the SPA can show a placeholder.
        if not _is_supported_width(sample_width):
            return self._unsupported_format("waveform", fmt)
        peaks = decode_pcm_peaks(
            pcm,
            sample_width=sample_width,
            channels=fmt.get("channels", 1),
            buckets=width,
        )
        png = encode_peaks_png(
            peaks,
            width=width,
            height=height,
            full_scale_value=_full_scale(sample_width),
        )
        return self.web.Response(
            body=png,
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )
