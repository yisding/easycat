"""The audio of a turn for the debugger: WAV downloads, waveforms, and echo checks."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any

from easycat.audio.convert import pcm_to_wav
from easycat.bundles.pcm import is_supported_width
from easycat.debugger._aec import aec_diagnostics
from easycat.debugger._audio import (
    MAX_ANALYZED_BYTES,
    TRACKS,
    AudioError,
    TurnAudio,
    turn_audio,
)
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._vad_whatif import vad_whatif
from easycat.debugger._waveform import waveform_png


def _answers_audio_errors(
    handler: Callable[[Any, Any], Awaitable[Any]],
) -> Callable[[Any, Any], Awaitable[Any]]:
    """Turn an :class:`AudioError` of a handler into its HTTP answer."""

    @wraps(handler)
    async def wrapper(self: RouteGroup, request: Any) -> Any:
        try:
            return await handler(self, request)
        except AudioError as exc:
            return self._error(exc.code, str(exc), status=exc.status)

    return wrapper


class AudioRoutes(RouteGroup):
    def route_table(self) -> list[Any]:
        return [
            self.web.get("/api/audio/concat/{turn}", self.download),
            self.web.get("/api/audio/waveform/{turn}", self.waveform),
            self.web.get("/api/aec/{turn}", self.aec),
            self.web.post("/api/aec/{turn}/vad-whatif", self.vad_whatif),
        ]

    @_answers_audio_errors
    async def download(self, request: Any) -> Any:
        """Send a track of the turn as one WAV file."""
        audio = self._audio(request, max_bytes=None)
        return self.web.Response(
            body=pcm_to_wav(audio.pcm, audio.format), content_type="audio/wav"
        )

    @_answers_audio_errors
    async def waveform(self, request: Any) -> Any:
        """Send a picture of a track of the turn. ``w`` and ``h`` are its size."""
        audio = self._audio(request)
        width = _size(request, "w", default=600, most=2000)
        height = _size(request, "h", default=80, most=400)
        return self.web.Response(
            body=waveform_png(audio.pcm, audio.format, width=width, height=height),
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @_answers_audio_errors
    async def aec(self, request: Any) -> Any:
        """Send the echo checks of the turn."""
        return self.web.json_response(aec_diagnostics(self.source, self._turn_id(request)))

    @_answers_audio_errors
    async def vad_whatif(self, request: Any) -> Any:
        """Run voice detection again with the sensitivity in ``?threshold=``.

        Only for a recording. A turn of a live session is not complete.
        """
        if self.source.is_live:
            return self.web.Response(
                status=405, text="vad-whatif is only supported for bundle sources"
            )
        turn_id = self._turn_id(request)
        try:
            sensitivity = float(request.query.get("threshold", 0.5))
        except ValueError:
            return self._bad_request("threshold must be a number")
        if not (0.0 <= sensitivity <= 1.0):
            return self._bad_request("threshold must be between 0 and 1")
        try:
            result = await vad_whatif(self.source, turn_id, sensitivity=sensitivity)
        except RuntimeError as exc:
            return self._error("VAD_UNAVAILABLE", str(exc), status=422)
        return self.web.json_response(result)

    def _audio(self, request: Any, *, max_bytes: int | None = MAX_ANALYZED_BYTES) -> TurnAudio:
        """Return the audio of the turn and the track that the request names."""
        turn_id = self._turn_id(request)
        track = request.query.get("track", "tts")
        if track not in TRACKS:
            raise self.web.HTTPBadRequest(text=f"invalid track; expected one of {sorted(TRACKS)}")
        audio = turn_audio(self.source, turn_id, track, max_bytes=max_bytes)
        if audio is None:
            raise AudioError(f"This turn has no {track} audio", code="NO_AUDIO", status=404)
        if not is_supported_width(audio.format.sample_width):
            raise AudioError(
                f"The debugger cannot play audio with samples of {audio.format.sample_width} "
                "byte, such as mu-law audio from a phone line",
                code="UNSUPPORTED_AUDIO",
                status=415,
            )
        return audio


def _size(request: Any, name: str, *, default: int, most: int) -> int:
    try:
        return max(1, min(most, int(request.query.get(name, default))))
    except ValueError:
        return default
