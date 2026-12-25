"""Transports that write down what they are given, for the tests of ``play_dtmf_tones``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from easycat.audio.format import AudioChunk
from easycat.events import TransportAudioDelivered
from easycat.providers import PROTECTED_PLAYBACK_CHUNK_ATTR
from easycat.session._session import Session
from tests._fakes import FakeTransport
from tests.session._session_core_helpers import _full_config

WAIT_S = 5.0


class RecordingTransport(FakeTransport):
    """Long-lived transport that records the outbound wire order."""

    def __init__(
        self,
        *,
        inbound: list[AudioChunk] | None = None,
        accepted: bool = True,
        tts_send_delay_s: float = 0.0,
        pause_after_tone_frames: int | None = None,
    ) -> None:
        super().__init__(accepted=accepted)
        self.wire: list[tuple[str, Any]] = []
        self._inbound = inbound or []
        self._closed = asyncio.Event()
        self._tts_send_delay_s = tts_send_delay_s
        self._pause_after = pause_after_tone_frames
        self.tone_frames = 0
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()
        self.inbound_consumed = asyncio.Event()
        self.audio_target: int | None = None
        self.audio_target_reached = asyncio.Event()

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        for chunk in self._inbound:
            yield chunk
        self.inbound_consumed.set()
        await self._closed.wait()

    async def disconnect(self) -> None:
        self.disconnected = True
        self._closed.set()

    async def send_audio(self, chunk: AudioChunk) -> bool:
        is_tone = bool(getattr(chunk, "_easycat_dtmf_tone", False))
        if not is_tone and self._tts_send_delay_s:
            await asyncio.sleep(self._tts_send_delay_s)
        self.sent.append(chunk)
        self.wire.append(("tone" if is_tone else "audio", chunk))
        if not is_tone and self.kinds().count("audio") == self.audio_target:
            self.audio_target_reached.set()
        if is_tone:
            self.tone_frames += 1
            if self.tone_frames == self._pause_after:
                self.paused.set()
                await self.resume.wait()
        return self.accepted

    async def clear_audio(self) -> None:
        self.clear_calls += 1
        self.wire.append(("clear", None))

    # ── helpers ──
    def tone_pcm(self) -> bytes:
        return b"".join(chunk.data for kind, chunk in self.wire if kind == "tone")

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.wire]


class _Token:
    mark_name: str | None = None


class GuardTransport(RecordingTransport):
    """Minimal ProtectedPlayback transport: defers clears while a guard is armed."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.active_token: object | None = None
        self.deferred_clear = False
        self.hold = asyncio.Event()
        self.hold.set()
        self.aborts: list[object | None] = []
        self.max_durations: list[float] = []
        self.guard_future: asyncio.Future[str] | None = None
        self.untagged_tones = 0
        self.ended = asyncio.Event()
        self.fence_result = True

    async def wait_playout_fence(self, *, timeout_s: float) -> bool:
        self.wire.append(("fence", timeout_s))
        return self.fence_result

    def begin_protected_playback(self, *, max_duration_s: float) -> object:
        token = _Token()
        self.active_token = token
        self.max_durations.append(max_duration_s)
        self.wire.append(("begin", None))
        return token

    async def end_protected_playback(self, token: object) -> asyncio.Future[str]:
        assert isinstance(token, _Token)
        assert token is self.active_token
        self.wire.append(("end", "easycat_dtmf_1"))
        token.mark_name = "easycat_dtmf_1"
        self.guard_future = asyncio.get_running_loop().create_future()
        self.ended.set()
        return self.guard_future

    def abort_protected_playback(self, token: object | None) -> None:
        self.aborts.append(token)
        self.active_token = None
        self.hold.set()

    def ack(self, outcome: str = "played") -> None:
        assert self.guard_future is not None
        self.guard_future.set_result(outcome)
        self.active_token = None
        if self.deferred_clear:
            self.deferred_clear = False
            self.wire.append(("clear", None))
        self.hold.set()

    async def clear_audio(self) -> None:
        if self.active_token is not None:
            self.deferred_clear = True
            self.hold.clear()
            self.wire.append(("clear_deferred", None))
            return
        await super().clear_audio()

    async def send_audio(self, chunk: AudioChunk) -> bool:
        is_tone = bool(getattr(chunk, "_easycat_dtmf_tone", False))
        if is_tone:
            if getattr(chunk, PROTECTED_PLAYBACK_CHUNK_ATTR, None) is not self.active_token:
                self.untagged_tones += 1
        else:
            await self.hold.wait()
        return await super().send_audio(chunk)


class MarkOnlyTransport(RecordingTransport):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.marks: list[str] = []

    async def send_playback_mark(self, name: str | None = None) -> str:
        mark = name or f"mark_{len(self.marks) + 1}"
        self.marks.append(mark)
        self.wire.append(("mark", mark))
        return mark


class RecordingAEC:
    def __init__(self) -> None:
        self.references: list[AudioChunk] = []

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk

    def feed_reference(self, chunk: AudioChunk) -> None:
        self.references.append(chunk)

    def version_info(self) -> dict[str, str]:
        return {"provider": "recording-aec"}


def tone_session(transport: FakeTransport, **overrides: Any) -> Session:
    return Session(_full_config(transport=transport, enable_vad=False, **overrides))


class ReportingTransport(RecordingTransport):
    """Delivery-reporting transport that re-chunks like LocalTransport/WebRTC.

    The delivered chunk is a fresh ``AudioChunk`` carrying only the routing
    fields a real reporting transport copies, never ad-hoc attributes.
    """

    reports_audio_delivery = True

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.bus: Any = None

    async def send_audio(self, chunk: AudioChunk) -> bool:
        accepted = await super().send_audio(chunk)
        delivered = AudioChunk(
            data=chunk.data,
            format=chunk.format,
            timestamp=chunk.timestamp,
            _easycat_dtmf_tone=getattr(chunk, "_easycat_dtmf_tone", False) is True,
        )
        await self.bus.emit(
            TransportAudioDelivered(
                chunk=delivered,
                session_id=getattr(chunk, "_easycat_session_id", None),
                turn_id=getattr(chunk, "_easycat_turn_id", None),
                turn_ref=getattr(chunk, "_easycat_turn_ref", None),
            )
        )
        return accepted
