"""ElevenLabs STT provider — Scribe v2 Realtime over WebSocket."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from easycat._internal.extras import get_package_version
from easycat._internal.numeric import is_finite_number
from easycat.audio.convert import PCM16StreamResampler
from easycat.audio.format import AudioChunk
from easycat.events import STTEvent, STTEventType
from easycat.stt._websocket_base import WebSocketSTTBase
from easycat.stt.base import word_timestamps_from_words

logger = logging.getLogger(__name__)

# How long to wait for ``committed_transcript`` after an end-of-turn
# commit before we give up and promote the most recent
# ``partial_transcript`` to a FINAL, so a stalled provider final does not
# leave the turn with zero transcript.  Surfaced as
# ``ElevenLabsSTTConfig.final_transcript_timeout_s`` for tuning; this
# module constant is the field's default and remains the monkeypatch
# seam used by the provider tests.
_FINAL_TRANSCRIPT_TIMEOUT_S = 5.0

_AUDIO_FORMATS: dict[int, str] = {
    8000: "pcm_8000",
    16000: "pcm_16000",
    22050: "pcm_22050",
    24000: "pcm_24000",
    44100: "pcm_44100",
    48000: "pcm_48000",
}


@dataclass(slots=True)
class _PendingManualCommit:
    """One manual commit awaiting its FIFO committed-transcript response."""

    final_received: asyncio.Event
    drop_late_final: bool = False
    final_lost_on_reconnect: bool = False


@dataclass
class ElevenLabsSTTConfig:
    """Configuration for the ElevenLabs STT provider.

    .. note::

       ``api_key`` defaults to ``""`` to support the inject-the-key-later
       workflow (e.g. constructing the config first and assigning the key
       before use).  A missing key is therefore *not* validated at
       construction time — it surfaces on the first live request rather
       than eagerly.  The :func:`easycat.stt.factory` path still
       fail-fasts on an empty key.
    """

    api_key: str = field(default="", repr=False)
    model: str = "scribe_v2_realtime"
    language: str | None = None
    base_url: str = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
    sample_rate: int = 16000
    # Endpointing strategy. ``"vad"`` (default) uses
    # Scribe v2 Realtime's *built-in* voice-activity detection to commit
    # segments automatically on detected silence — no external VAD needed.
    # ``"manual"`` defers every commit to EasyCat's turn manager.
    commit_strategy: str = "vad"  # "vad" or "manual"
    # Bounded wait (seconds) for ElevenLabs' ``committed_transcript`` after an
    # end-of-turn commit before promoting the most recent partial to FINAL.
    # Also bounds how long a native-endpointing (VAD) turn waits for speech on
    # a reconnected socket before the transcript the drop cut off ends the
    # turn (the fresh socket has nothing to VAD-commit if the user had already
    # stopped talking). Defaults to ``_FINAL_TRANSCRIPT_TIMEOUT_S`` (read at construction time)
    # so the provider tests can still monkeypatch that module constant.
    final_transcript_timeout_s: float = field(default_factory=lambda: _FINAL_TRANSCRIPT_TIMEOUT_S)
    include_timestamps: bool = False
    # Built-in VAD tuning, applied only when ``commit_strategy``
    # is ``"vad"``. ``None`` leaves the server default in place
    # (vad_threshold≈0.4, vad_silence_threshold_secs≈1.5,
    # min_speech_duration_ms≈100, min_silence_duration_ms≈100).
    vad_threshold: float | None = None
    vad_silence_threshold_secs: float | None = None
    min_speech_duration_ms: int | None = None
    min_silence_duration_ms: int | None = None
    # Bias Scribe v2 Realtime toward domain vocabulary (names, jargon).
    # Up to 50 terms of up to 20 characters each; sent as repeated query
    # params. ``None`` sends none.
    keyterms: list[str] | None = None
    # Strip filler words, false starts, and disfluencies from transcripts.
    no_verbatim: bool = False
    # Include the detected language code on committed transcripts (realtime).
    # ElevenLabs only carries language_code on committed_transcript_with_
    # timestamps events, so enabling this forces include_timestamps on too.
    include_language_detection: bool = False
    # Zero-retention mode: when False, ElevenLabs does not store request audio
    # or transcripts (history/abuse logging off). ``True`` keeps the server
    # default.
    enable_logging: bool = True
    # Optional override for testing
    ws_connect: Any = field(default=None, repr=False)
    event_bus: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        normalized_commit_strategy = (
            self.commit_strategy.strip().lower() if isinstance(self.commit_strategy, str) else ""
        )
        if normalized_commit_strategy not in {"vad", "manual"}:
            raise ValueError(
                "ElevenLabsSTTConfig.commit_strategy must be 'vad' or 'manual' "
                f"(got {self.commit_strategy!r})"
            )
        self.commit_strategy = normalized_commit_strategy

        if (
            not is_finite_number(self.final_transcript_timeout_s)
            or self.final_transcript_timeout_s <= 0
        ):
            raise ValueError(
                "ElevenLabsSTTConfig.final_transcript_timeout_s must be a finite positive number"
            )
        self.final_transcript_timeout_s = float(self.final_transcript_timeout_s)

        if (
            isinstance(self.sample_rate, bool)
            or not isinstance(self.sample_rate, int)
            or self.sample_rate not in _AUDIO_FORMATS
        ):
            raise ValueError(
                "ElevenLabsSTTConfig.sample_rate must be one of "
                f"{sorted(_AUDIO_FORMATS)} Hz (got {self.sample_rate!r})"
            )
        if self.keyterms is not None:
            if len(self.keyterms) > 50:
                raise ValueError(
                    "ElevenLabsSTTConfig.keyterms accepts at most 50 terms, "
                    f"got {len(self.keyterms)}"
                )
            for term in self.keyterms:
                if len(term) > 20:
                    raise ValueError(
                        "ElevenLabsSTTConfig.keyterms entries must be <= 20 "
                        f"characters, got {term!r}"
                    )


class ElevenLabsSTT(WebSocketSTTBase):
    """Streaming STT using ElevenLabs Scribe v2 Realtime.

    A WebSocket connection is opened on ``start_stream`` and audio chunks are
    forwarded in real time. The model has *built-in voice-activity detection*;
    with the default ``commit_strategy="vad"`` the server commits transcript
    segments automatically on detected silence, so no external VAD is required.
    Set ``commit_strategy="manual"`` to defer all commits to EasyCat's turn
    manager instead.
    """

    def __init__(self, config: ElevenLabsSTTConfig) -> None:
        super().__init__(
            provider_name="elevenlabs_stt",
            provider_error_name="elevenlabs",
        )
        self._config = config
        self._audio_pending_commit: bool = False
        # Monotonic count of realtime audio chunks streamed this session, and
        # the count already acknowledged committed. A committed_transcript can
        # arrive *after* newer audio has been streamed (manual commit_segment()
        # followed by more send_audio(), or VAD auto-commit while speech
        # resumes), so the pending flag is cleared only when the commit
        # actually covers the latest audio — never unconditionally.
        self._audio_epoch: int = 0
        self._committed_through_epoch: int = 0
        # Audio epoch the server has demonstrably *transcribed* (bounded by the
        # latest partial_transcript). An unsolicited VAD commit covers up to
        # here — not necessarily the newest audio — so trailing audio streamed
        # after the server's commit decision is not treated as committed.
        self._transcribed_through_epoch: int = 0
        # ElevenLabs does not attach a request id to committed transcripts.
        # Manual commit acknowledgements are ordered on one socket, so retain
        # a FIFO waiter for each sent commit instead of letting an older final
        # release a newer end-of-turn waiter. An empty queue means the next
        # committed transcript is an unsolicited server VAD commit.
        self._pending_manual_commits: deque[_PendingManualCommit] = deque()
        # Latest partial transcript text, promoted to a FINAL if the
        # committed transcript stalls past the timeout.
        self._partial_text: str = ""
        # Native endpointing (server VAD) only: the partial a
        # socket reconnect cut off, held until we learn whether the user kept
        # talking. Speech on the fresh socket releases it as a mid-turn FINAL
        # (``ends_turn=False``); if the fresh socket stays silent, the server
        # has no audio to VAD-commit, so ``_reconnect_endpoint_timer`` releases
        # it as the turn's endpoint (``ends_turn=True``) instead of leaving the
        # turn open until the user happens to speak again.
        self._reconnect_held_text: str = ""
        self._reconnect_endpoint_timer: asyncio.TimerHandle | None = None
        self._audio_resampler = PCM16StreamResampler(config.sample_rate)

    def _build_ws_url(self) -> str:
        from urllib.parse import urlencode

        # The detected language_code is only delivered on
        # committed_transcript_with_timestamps events, which require
        # include_timestamps=true — so language detection implies timestamps,
        # otherwise the flag would be silently inert (STTEvent.language stays
        # empty). Force timestamps on when language detection is requested.
        include_timestamps = (
            self._config.include_timestamps or self._config.include_language_detection
        )
        params: dict[str, str] = {
            "model_id": self._config.model,
            "audio_format": _AUDIO_FORMATS[self._config.sample_rate],
            "commit_strategy": self._config.commit_strategy,
            "include_timestamps": str(include_timestamps).lower(),
        }
        if self._config.language:
            params["language_code"] = self._config.language
        if self._config.include_language_detection:
            params["include_language_detection"] = "true"
        # Zero-retention is opt-in; only send the param when disabling logging
        # so a default config keeps the server default (logging on).
        if not self._config.enable_logging:
            params["enable_logging"] = "false"
        # Built-in VAD tuning is only meaningful under the "vad" commit
        # strategy; omit any unset param so the server default applies.
        if self._config.commit_strategy == "vad":
            vad_params: dict[str, float | int | None] = {
                "vad_threshold": self._config.vad_threshold,
                "vad_silence_threshold_secs": self._config.vad_silence_threshold_secs,
                "min_speech_duration_ms": self._config.min_speech_duration_ms,
                "min_silence_duration_ms": self._config.min_silence_duration_ms,
            }
            for name, value in vad_params.items():
                if value is not None:
                    params[name] = str(value)
        if self._config.no_verbatim:
            params["no_verbatim"] = "true"
        # ``keyterms`` is sent as one repeated query param per term, so build
        # the query with ``doseq`` and pass the list through as-is.
        query: dict[str, str | list[str]] = dict(params)
        if self._config.keyterms:
            query["keyterms"] = self._config.keyterms
        return f"{self._config.base_url}?{urlencode(query, doseq=True)}"

    # -- Lifecycle hooks ---------------------------------------------------

    async def _on_start(self) -> None:
        headers = {"xi-api-key": self._config.api_key}
        self._audio_resampler.reset()
        self._audio_pending_commit = False
        self._partial_text = ""
        self._cancel_reconnect_endpoint_timer()
        self._reconnect_held_text = ""
        self._audio_epoch = 0
        self._committed_through_epoch = 0
        self._transcribed_through_epoch = 0
        self._pending_manual_commits.clear()
        await self._connect_websocket(
            url=self._build_ws_url(),
            headers=headers,
            event_bus=self._config.event_bus,
            connect_fn=self._config.ws_connect,
            on_reconnect=self._on_reconnect,
        )

    async def _on_reconnect(self) -> None:
        """Recover local state after a transparent reconnect.

        The ElevenLabs realtime session is fully configured via the
        connection URL's query params (model, audio format, commit
        strategy, language), so nothing needs to be re-sent.  Its mere
        presence flips ``recv_iter`` from "re-raise on drop" to
        "reconnect and keep yielding".  The fresh socket starts with an
        empty server-side audio buffer, so reset the pending-commit flag
        to match.
        """
        had_uncommitted_audio = (
            self._audio_pending_commit
            or self._audio_epoch > self._committed_through_epoch
            or bool(self._pending_manual_commits)
        )
        # Only the server's VAD can end a native-endpointing turn. With no
        # manual commit in flight, nothing else is driving this turn's
        # endpoint, so the cut-off partial must be held for the fallback.
        server_vad_owns_endpoint = (
            self._config.commit_strategy == "vad" and not self._pending_manual_commits
        )
        self._audio_resampler.reset()
        self._audio_pending_commit = False
        # Fresh socket: nothing is buffered server-side and any manual commit
        # we were awaiting will never be acked. Wake those waiters so an
        # end-of-turn commit can promote its partial immediately instead of
        # waiting out the full final-transcript timeout. The FIFO records must
        # then be discarded: finals on the fresh socket cannot acknowledge
        # commits from the disconnected one.
        self._committed_through_epoch = self._audio_epoch
        for pending_commit in self._pending_manual_commits:
            pending_commit.final_lost_on_reconnect = True
            pending_commit.final_received.set()
        self._pending_manual_commits.clear()
        if had_uncommitted_audio:
            logger.warning(
                "ElevenLabs reconnected with uncommitted audio; containing the "
                "prior socket epoch before continuing"
            )
            if server_vad_owns_endpoint:
                self._hold_partial_at_reconnect()
            else:
                # A dropped socket is a transport boundary, not an endpoint:
                # the promoted FINAL must not end a native-endpointing turn.
                self._promote_partial_to_final(ends_turn=False)

    def _hold_partial_at_reconnect(self) -> None:
        """Hold the cut-off partial until the fresh socket shows what follows.

        A socket drop is a transport boundary, not an endpoint, so the partial
        must not end the turn while the user may still be talking. But the
        fresh socket starts with an empty server-side buffer: if the user had
        already stopped, it only ever receives silence, ElevenLabs' VAD has
        nothing to commit, and no endpoint-bearing FINAL would ever arrive.
        Hold the text and arm a bounded fallback (``final_transcript_timeout_s``,
        the same bound used for a stalled end-of-turn commit) that releases it
        as the turn's endpoint unless speech on the fresh socket releases it
        first as a mid-turn segment.
        """
        if not self._partial_text:
            return
        # Any newer speech would already have released an older hold, so this
        # only matters if two drops land without a partial in between.
        self._release_reconnect_held_final(ends_turn=False)
        self._reconnect_held_text = self._partial_text
        self._partial_text = ""
        timer: asyncio.TimerHandle | None = None

        def _fire() -> None:
            if timer is not self._reconnect_endpoint_timer:
                return
            self._reconnect_endpoint_timer = None
            if not self._running:
                # end_stream() owns the release from here; never emit after it.
                return
            logger.warning(
                "No speech from ElevenLabs within %.1fs of reconnecting; ending the "
                "turn with the %d-char transcript cut off by the dropped socket",
                self._config.final_transcript_timeout_s,
                len(self._reconnect_held_text),
            )
            self._release_reconnect_held_final(ends_turn=True)

        timer = asyncio.get_running_loop().call_later(
            self._config.final_transcript_timeout_s, _fire
        )
        self._reconnect_endpoint_timer = timer

    def _cancel_reconnect_endpoint_timer(self) -> None:
        timer = self._reconnect_endpoint_timer
        self._reconnect_endpoint_timer = None
        if timer is not None:
            timer.cancel()

    def _release_reconnect_held_final(self, *, ends_turn: bool) -> None:
        """Emit the transcript held at a reconnect boundary, once."""
        self._cancel_reconnect_endpoint_timer()
        text = self._reconnect_held_text
        if not text:
            return
        self._reconnect_held_text = ""
        self._emit_event(
            STTEvent(
                type=STTEventType.FINAL,
                text=text,
                language=self._config.language,
                ends_turn=ends_turn,
            )
        )

    async def _on_audio(self, chunk: AudioChunk) -> None:
        payload_audio = self._audio_resampler.process(
            chunk.data,
            chunk.format.sample_rate,
        )
        await self._append_audio(payload_audio)

    async def _append_audio(self, data: bytes) -> None:
        if self._ws is None or not data:
            return
        payload = json.dumps(
            {
                "message_type": "input_audio_chunk",
                "audio_base_64": base64.b64encode(data).decode(),
                "commit": False,
                "sample_rate": self._config.sample_rate,
            }
        )
        await self._ws.send(payload)
        self._audio_pending_commit = True
        self._audio_epoch += 1

    async def _flush_audio_resampler(self) -> None:
        await self._append_audio(self._audio_resampler.finish())

    async def _on_commit_segment(self) -> bool:
        # EasyCat is driving the endpoint: the held text precedes this segment.
        self._release_reconnect_held_final(ends_turn=False)
        return await self._send_commit(wait_for_final=False)

    async def _on_end(self) -> None:
        # The stream is ending: deliver any held reconnect-boundary text ahead
        # of the final commit's transcript, and disarm its fallback timer.
        self._release_reconnect_held_final(ends_turn=True)
        if self._ws is not None and self._audio_pending_commit:
            await self._send_commit(wait_for_final=True)

        # ElevenLabs keeps the realtime socket open after delivering the
        # committed transcript, so draining first would block in the receive
        # loop until the close timeout fires. Close-before-drain wakes the
        # receive loop, keeping turn-to-agent latency low. Cleanup failures
        # propagate to STTBase so the exact socket remains retry-owned.
        await self._close_active_websocket(close_before_drain=True)

    async def _send_commit(self, *, wait_for_final: bool) -> bool:
        ws = self._ws
        if ws is None:
            return False
        await self._flush_audio_resampler()
        if not self._audio_pending_commit:
            return False

        final_received = asyncio.Event()
        pending_commit = _PendingManualCommit(final_received=final_received)
        # Reserve the FIFO slot before sending. The receive loop can process a
        # very fast committed_transcript while ``ws.send`` is still suspended.
        self._pending_manual_commits.append(pending_commit)
        try:
            await ws.send(
                json.dumps(
                    {
                        "message_type": "input_audio_chunk",
                        "audio_base_64": "",
                        "commit": True,
                        "sample_rate": self._config.sample_rate,
                    }
                )
            )
        except Exception:
            logger.debug("Error sending realtime commit", exc_info=True)
            self._discard_pending_manual_commit(pending_commit)
            return False

        self._audio_pending_commit = False
        # This commit covers everything streamed so far; its ack is the next
        # committed_transcript we receive while a manual commit is in flight.
        self._committed_through_epoch = self._audio_epoch
        if wait_for_final:
            final_unavailable = False
            try:
                await asyncio.wait_for(
                    final_received.wait(), timeout=self._config.final_transcript_timeout_s
                )
            except TimeoutError:
                final_unavailable = True
                # Give up on ElevenLabs' committed transcript and promote
                # whatever we've streamed via ``partial_transcript`` so the
                # session can still drive the agent.  The real committed
                # transcript, if it arrives later, will be dropped via
                # ``drop_late_final`` so the turn doesn't receive two FINAL
                # events.
                logger.warning(
                    "Timed out after %.1fs waiting for final transcript from "
                    "ElevenLabs; promoting %d-char partial to FINAL",
                    self._config.final_transcript_timeout_s,
                    len(self._partial_text),
                )
            final_unavailable = final_unavailable or pending_commit.final_lost_on_reconnect
            if final_unavailable:
                if pending_commit.final_lost_on_reconnect:
                    logger.warning(
                        "ElevenLabs reconnect invalidated an in-flight final transcript; "
                        "promoting %d-char partial to FINAL",
                        len(self._partial_text),
                    )
                if self._promote_partial_to_final():  # noqa: SIM102 nested branches preserve decision context
                    # Only suppress the late committed transcript when we
                    # actually promoted a partial to a FINAL.  If no partial
                    # ever arrived, a real ``committed_transcript`` showing up
                    # during the close/drain path is the turn's only
                    # transcript and must not be dropped.
                    if self._pending_manual_commit_is_active(pending_commit):
                        pending_commit.drop_late_final = True
        return True

    def _handle_json_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("message_type") or msg.get("type", "")
        if msg_type == "partial_transcript":
            self._handle_partial_transcript(msg)
        elif msg_type in {"committed_transcript", "committed_transcript_with_timestamps"}:
            self._handle_committed_transcript(msg)

    def _handle_partial_transcript(self, msg: dict[str, Any]) -> None:
        text = msg.get("text", "")
        if not text:
            return
        # Speech resumed on the fresh socket: the reconnect-held text is a
        # mid-turn segment, and the server's VAD will endpoint the turn.
        self._release_reconnect_held_final(ends_turn=False)
        self._partial_text = text
        # A partial means the server is transcribing audio it has not yet
        # committed, so there is genuinely uncommitted audio. Re-arm the
        # pending flag — this recovers the case where an earlier (stale)
        # committed_transcript optimistically cleared it while speech had
        # already resumed.
        self._audio_pending_commit = True
        # The server has now transcribed through the latest audio epoch; a
        # subsequent VAD commit covers at most this much.
        self._transcribed_through_epoch = self._audio_epoch
        self._emit_event(
            STTEvent(
                type=STTEventType.PARTIAL,
                text=text,
                confidence=msg.get("confidence"),
                language=msg.get("language_code") or self._config.language,
            )
        )

    def _promote_partial_to_final(self, *, ends_turn: bool = True) -> bool:
        """Emit and clear the latest partial when its socket epoch cannot finish.

        ``ends_turn=False`` marks a transport-boundary FINAL (socket reconnect)
        that must not end a native-endpointing turn; the end-of-turn commit
        timeout promotion keeps the default ``True``.
        """
        if not self._partial_text:
            return False
        self._emit_event(
            STTEvent(
                type=STTEventType.FINAL,
                text=self._partial_text,
                language=self._config.language,
                ends_turn=ends_turn,
            )
        )
        self._partial_text = ""
        return True

    def _reconcile_pending_commit_on_committed(self) -> _PendingManualCommit | None:
        """Clear the pending-commit flag only when the committed transcript
        actually covers the latest audio we've streamed.

        A committed transcript can arrive *after* newer audio was sent (manual
        commit_segment() then more send_audio(), or a VAD auto-commit while
        speech resumed); clearing unconditionally would make _on_end()
        skip the final commit for that newer audio and drop the trailing
        segment.
        """
        pending_commit: _PendingManualCommit | None = None
        if self._pending_manual_commits:
            # Ack of a manual commit we sent. Clear only if no audio was
            # streamed after that commit was requested; otherwise the newer
            # audio is still uncommitted and must be flushed at end-of-turn.
            pending_commit = self._pending_manual_commits.popleft()
        else:
            # Unsolicited server VAD commit. It covers what the server has
            # transcribed (bounded by the latest partial), not necessarily the
            # newest audio.
            self._committed_through_epoch = max(
                self._committed_through_epoch, self._transcribed_through_epoch
            )
        if self._audio_epoch <= self._committed_through_epoch:
            self._audio_pending_commit = False
        return pending_commit

    def _handle_committed_transcript(self, msg: dict[str, Any]) -> None:
        text = msg.get("text", "")

        if self._transcribed_through_epoch <= self._committed_through_epoch:
            # Some valid VAD commits arrive without a preceding
            # ``partial_transcript``. The committed transcript itself proves
            # the server transcribed a segment, but not that it covered newer
            # trailing audio streamed before this message was processed. With
            # no partial boundary, acknowledge only the next uncommitted epoch
            # so resumed speech stays pending for end_stream().
            self._transcribed_through_epoch = max(
                self._transcribed_through_epoch,
                min(self._audio_epoch, self._committed_through_epoch + 1),
            )

        pending_commit = self._reconcile_pending_commit_on_committed()
        if pending_commit is not None and pending_commit.drop_late_final:
            # A previous ``_send_commit`` already gave up on this committed
            # transcript and promoted the accumulated partial to a FINAL, so
            # silently discard this late revision to avoid emitting a second
            # FINAL for the same turn.
            logger.debug(
                "Dropping late ElevenLabs committed_transcript (already promoted partial)"
            )
            self._partial_text = ""
            pending_commit.final_received.set()
            return
        # An empty committed transcript is still the server's acknowledgment
        # of a manual or VAD commit (for example, a silence-only segment).
        # Keep the control-boundary reconciliation above and release the waiter
        # below, but do not expose an empty FINAL to downstream consumers.
        if text:
            # A silence-only (empty) commit is not speech, so it leaves a
            # reconnect hold armed; a real transcript follows the held text.
            self._release_reconnect_held_final(ends_turn=False)
            self._emit_event(
                STTEvent(
                    type=STTEventType.FINAL,
                    text=text,
                    confidence=msg.get("confidence"),
                    language=msg.get("language_code") or self._config.language,
                    word_timestamps=word_timestamps_from_words(msg.get("words")),
                )
            )
        self._partial_text = ""
        if pending_commit is not None:
            pending_commit.final_received.set()

    def _on_receive_loop_end(self) -> None:
        # The socket is gone for good (or deliberately closed after
        # _on_end already released): never strand held text behind the
        # stream's terminal sentinel.
        self._release_reconnect_held_final(ends_turn=True)

    def _pending_manual_commit_is_active(self, pending_commit: _PendingManualCommit) -> bool:
        return any(commit is pending_commit for commit in self._pending_manual_commits)

    def _discard_pending_manual_commit(self, pending_commit: _PendingManualCommit) -> None:
        for commit in tuple(self._pending_manual_commits):
            if commit is pending_commit:
                self._pending_manual_commits.remove(commit)
                break

    def version_info(self) -> dict[str, str]:
        return {
            "provider": "elevenlabs",
            "model": self._config.model,
            "api_version": "v1",
            "sdk_version": get_package_version("websockets"),
        }
