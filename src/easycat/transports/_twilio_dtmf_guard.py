"""Protected playback for in-band DTMF on Twilio Media Streams."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from easycat._internal.numeric import is_finite_number
from easycat.audio.dtmf_tones import DTMF_MARK_PREFIX
from easycat.audio.format import AudioChunk
from easycat.providers import PROTECTED_PLAYBACK_CHUNK_ATTR

if TYPE_CHECKING:
    from easycat.audio.dtmf_tones import DTMFPlaybackOutcome
    from easycat.transports.twilio import TwilioTransportConfig

logger = logging.getLogger(__name__)


# Mark-name prefixes for in-band DTMF protected playback (see
# ``easycat.providers.ProtectedPlayback``).
_DTMF_FENCE_MARK_PREFIX = f"{DTMF_MARK_PREFIX}fence_"
_DTMF_GUARD_MARK_PREFIX = DTMF_MARK_PREFIX
# Twilio echoes only the mark name, so a caller-supplied mark in this
# namespace could resolve a fence or guard; ``send_mark`` rejects it.
_RESERVED_MARK_PREFIX = _DTMF_GUARD_MARK_PREFIX


class _ProtectedGuard:
    """One armed protected-playback (in-band DTMF) clear guard.

    The guard is the opaque token returned by ``begin_protected_playback``.
    It is keyed by the ``streamSid`` it was armed on, so stream teardown and a
    replacement ``start`` (gh 1103) only ever resolve their own guards.
    """

    __slots__ = ("deadline", "future", "mark_name", "owner", "stream_sid", "timer")

    def __init__(
        self,
        *,
        owner: object,
        stream_sid: str,
        deadline: float,
        future: asyncio.Future[DTMFPlaybackOutcome],
    ) -> None:
        self.owner = owner
        self.stream_sid = stream_sid
        self.deadline = deadline
        self.future = future
        self.mark_name: str | None = None
        self.timer: asyncio.TimerHandle | None = None


def _log_deferred_clear_failure(task: asyncio.Task[None]) -> None:
    """Consume a failed scheduled deferred-clear write (best effort)."""
    if not task.cancelled() and task.exception() is not None:
        logger.debug("Writing an expired guard's deferred Twilio clear failed")


def _dtmf_clock() -> float:
    """Return the event-loop clock (the one ``call_at`` deadlines use)."""
    try:
        return asyncio.get_running_loop().time()
    except RuntimeError:
        return time.monotonic()


class TwilioProtectedPlaybackMixin:
    """Implements :class:`~easycat.providers.ProtectedPlayback` for Twilio.

    While a guard is armed, ``clear_audio`` is deferred (so a barge-in cannot
    cut a key sequence in half on the wire) and untagged outbound audio is
    held behind the deferred clear. When the guard's mark is acknowledged the
    deferred ``clear`` is written first, then held audio flows. Guards
    self-expire at their deadline and are aborted on stream teardown, keyed by
    ``streamSid`` so a replacement stream is never touched.
    """

    # Provided by the Twilio protocol mixin.
    _config: TwilioTransportConfig
    _stream_sid: str | None
    _current_ws: Any
    _send_mark_frame: Any
    _send_clear_frame: Any

    def _init_protected_playback(self) -> None:
        self._dtmf_guards: deque[_ProtectedGuard] = deque()
        self._dtmf_fence_waiters: dict[str, tuple[str, asyncio.Future[bool]]] = {}
        self._clear_deferred = False
        self._dtmf_releasing = False
        self._hold_released = asyncio.Event()
        self._hold_released.set()
        self._dtmf_mark_seq = 0
        self._dtmf_fence_seq = 0
        self._dtmf_fence_stream_sid: str | None = None
        self._dtmf_echo_suppress_until: dict[str, float] = {}
        self._dtmf_release_task: asyncio.Task[None] | None = None
        self._suppressed_inbound_dtmf = 0

    @property
    def suppressed_inbound_dtmf(self) -> int:
        """Inbound ``dtmf`` events dropped as likely echo of EasyCat's own tones."""
        return self._suppressed_inbound_dtmf

    def protected_playback_stream_id(self) -> str | None:
        """Return the ``streamSid`` of the active stream, or ``None``.

        The session binds an in-band DTMF burst to this identity when the
        burst is submitted, and calls the burst off before any fence or tone
        if a replacement stream became active while it waited.
        """
        return self._stream_sid

    async def wait_playout_fence(self, *, timeout_s: float) -> bool:
        """Send a fence mark and wait for Twilio to echo it.

        Returns ``True`` once everything queued before the fence has left
        Twilio's buffer, either played or discarded by a ``clear``: the echo
        proves the audio is no longer queued, not that it was heard. Returns
        ``False`` on timeout, when no stream is active, or when the stream
        stopped or was replaced (gh 1103) during the wait. Clears issued
        during the fence are not deferred, and Twilio echoes pending marks on
        ``clear``, so a barge-in ends the wait promptly.

        The stream active when the fence starts is recorded before any early
        return; :meth:`begin_protected_playback` refuses to arm a guard on a
        different stream, so a fence that ended because the stream was
        replaced never protects tones on the replacement.
        """
        if not is_finite_number(timeout_s) or timeout_s <= 0:
            raise ValueError("timeout_s must be a positive finite number")
        stream_sid = self._stream_sid
        self._dtmf_fence_stream_sid = stream_sid
        if stream_sid is None:
            return False
        # A deferred clear left behind by an aborted guard is flushed first so
        # it cannot be carried into (and delayed by) the next guard.
        await self._flush_stale_deferred_clear()
        if self._stream_sid != stream_sid:
            return False
        self._dtmf_fence_seq += 1
        name = f"{_DTMF_FENCE_MARK_PREFIX}{self._dtmf_fence_seq}"
        waiter: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._dtmf_fence_waiters[name] = (stream_sid, waiter)
        try:
            try:
                sent = await self._send_mark_frame(name)
            except RuntimeError:
                return False
            if not sent or self._stream_sid != stream_sid:
                return False
            try:
                echoed = await asyncio.wait_for(asyncio.shield(waiter), timeout_s)
            except TimeoutError:
                return False
            return echoed and self._stream_sid == stream_sid
        finally:
            self._dtmf_fence_waiters.pop(name, None)

    def begin_protected_playback(self, *, max_duration_s: float) -> object:
        """Arm the clear guard synchronously and return its opaque token.

        Raises :class:`RuntimeError` when no stream is active, or when the
        stream the preceding :meth:`wait_playout_fence` started on is no
        longer the active one (it stopped or was replaced during the fence).
        Each fence's recorded stream is consumed by the next call.
        """
        if not is_finite_number(max_duration_s) or max_duration_s <= 0:
            raise ValueError("max_duration_s must be a positive finite number")
        fence_stream_sid = self._dtmf_fence_stream_sid
        self._dtmf_fence_stream_sid = None
        stream_sid = self._stream_sid
        if stream_sid is None or self._current_ws() is None:
            raise RuntimeError("Cannot protect Twilio playback without an active stream")
        if fence_stream_sid is not None and fence_stream_sid != stream_sid:
            raise RuntimeError("Twilio stream changed during the DTMF playout fence")
        loop = asyncio.get_running_loop()
        guard = _ProtectedGuard(
            owner=self,
            stream_sid=stream_sid,
            deadline=loop.time() + max_duration_s,
            future=loop.create_future(),
        )
        guard.timer = loop.call_at(guard.deadline, self._expire_guard, guard)
        self._dtmf_guards.append(guard)
        if self._clear_deferred:
            # A clear deferred by an earlier guard that expired or was aborted
            # after this burst's fence started is carried into this guard.
            # Keep the hold invariant (a live guard plus a deferred clear means
            # the hold is closed) so held sends block instead of busy-spinning.
            self._hold_released.clear()
        return guard

    async def end_protected_playback(
        self,
        token: object,
    ) -> asyncio.Future[DTMFPlaybackOutcome]:
        """Send the guard's ``easycat_dtmf_N`` mark; the future resolves on its ack.

        Because the wire ``clear`` is never written while a guard is pending,
        a guard-mark ack means the tones were played. The future resolves
        ``"disconnected"`` when the mark cannot be sent or the stream ends,
        and ``"timeout"`` when the guard deadline passes first.
        """
        if not isinstance(token, _ProtectedGuard) or token.owner is not self:
            raise ValueError("Unknown Twilio protected-playback token")
        guard = token
        if guard.future.done() or guard.mark_name is not None:
            return guard.future
        self._dtmf_mark_seq += 1
        name = f"{_DTMF_GUARD_MARK_PREFIX}{self._dtmf_mark_seq}"
        guard.mark_name = name
        if self._stream_sid != guard.stream_sid:
            self._drop_guard(guard, "disconnected")
            return guard.future
        try:
            sent: str | None = await self._send_mark_frame(name)
        except RuntimeError:
            sent = None
        if not sent and not guard.future.done():
            self._drop_guard(guard, "disconnected")
        return guard.future

    def abort_protected_playback(self, token: object | None) -> None:
        """Release one guard early, or every guard and fence when *token* is ``None``.

        A clear deferred by the aborted guard is not dropped: held audio is
        woken and writes the deferred ``clear`` before it is sent, so a
        barge-in still wipes what it was meant to.
        """
        if token is None:
            for _stream_sid, waiter in self._dtmf_fence_waiters.values():
                if not waiter.done():
                    waiter.set_result(False)
            for guard in list(self._dtmf_guards):
                self._drop_guard(guard, "disconnected")
            self._open_hold_unless_releasing()
            return
        if not isinstance(token, _ProtectedGuard) or token.owner is not self:
            logger.debug("Ignoring abort for an unknown Twilio protected-playback token")
            return
        self._drop_guard(token, "disconnected")

    def _finish_guard(self, guard: _ProtectedGuard, outcome: DTMFPlaybackOutcome) -> None:
        """Resolve *guard* once and start the inbound-DTMF echo-suppression tail.

        The tail is keyed by the guard's ``streamSid`` so ending a replaced
        stream's guard never drops caller keys on the replacement stream.
        """
        if guard.timer is not None:
            guard.timer.cancel()
            guard.timer = None
        if not guard.future.done():
            guard.future.set_result(outcome)
        now = _dtmf_clock()
        tails = {
            sid: until for sid, until in self._dtmf_echo_suppress_until.items() if until > now
        }
        until = now + self._config.dtmf_echo_suppress_tail_ms / 1000
        tails[guard.stream_sid] = max(tails.get(guard.stream_sid, 0.0), until)
        self._dtmf_echo_suppress_until = tails

    def _drop_guard(self, guard: _ProtectedGuard, outcome: DTMFPlaybackOutcome) -> None:
        """Remove one guard; wake held audio (it flushes any deferred clear)."""
        with contextlib.suppress(ValueError):
            self._dtmf_guards.remove(guard)
        self._finish_guard(guard, outcome)
        if not self._dtmf_guards:
            self._open_hold_unless_releasing()

    def _open_hold_unless_releasing(self) -> None:
        """Wake held audio unless a deferred clear is being written.

        While :meth:`_release_guards` writes a clear it owns the hold: it loops
        over any clear deferred meanwhile and opens the hold only after the
        last one is on the wire. Opening it here instead would let held sends
        overtake that clear, and leave them polling an already-set event that
        never yields to the task finishing the write.
        """
        if not self._dtmf_releasing:
            self._hold_released.set()

    def _expire_guard(self, guard: _ProtectedGuard) -> None:
        """Timer callback: resolve a guard whose deadline passed before its ack."""
        guard.timer = None
        if not self._is_live_guard_token(guard):
            return
        logger.debug("Twilio protected-playback guard expired before its mark was acknowledged")
        self._drop_guard(guard, "timeout")
        if not self._dtmf_guards and self._clear_deferred:
            # Nothing else may arrive to flush the barge-in clear deferred
            # behind this guard, and Twilio could keep playing the speech it
            # was meant to wipe. Held sends still wait for the clear (the hold
            # loop re-checks ``_clear_deferred``), and stream teardown drops
            # the deferral, so the clear stays scoped to this stream.
            self._schedule_deferred_clear()

    def _schedule_deferred_clear(self) -> None:
        """Write a pending deferred clear from a task the transport owns."""
        task = self._dtmf_release_task
        if task is not None and not task.done():
            return
        task = asyncio.get_running_loop().create_task(self._release_guards())
        task.add_done_callback(_log_deferred_clear_failure)
        self._dtmf_release_task = task

    async def _guard_active(self) -> bool:
        """Return whether a guard is armed, expiring (and releasing) stale ones."""
        if not self._dtmf_guards:
            return False
        now = _dtmf_clock()
        expired = [guard for guard in self._dtmf_guards if guard.deadline <= now]
        for guard in expired:
            self._dtmf_guards.remove(guard)
            self._finish_guard(guard, "timeout")
        if expired and not self._dtmf_guards:
            await self._release_guards()
        return bool(self._dtmf_guards)

    async def _release_guards(self) -> None:
        """Write a deferred ``clear`` (if any), then release held outbound audio.

        The hold stays closed while the clear is written so held media can
        never overtake it on the wire. Re-entrant callers return immediately
        and the active releaser loops if a new deferral lands meanwhile.
        """
        if self._dtmf_releasing:
            return
        self._dtmf_releasing = True
        try:
            while self._clear_deferred and not self._dtmf_guards:
                self._clear_deferred = False
                self._hold_released.clear()
                logger.debug("Writing deferred Twilio clear after protected playback")
                await self._send_clear_frame()
        finally:
            self._dtmf_releasing = False
            if not self._clear_deferred:
                self._hold_released.set()

    def _abort_guards(self, stream_sid: str | None) -> None:
        """Resolve *stream_sid*'s guards and fences as ``"disconnected"``.

        Used on stream teardown, so the deferred clear is dropped without being
        written. Keyed by ``streamSid``: a replacement stream's state is never
        touched (gh 1103). ``None`` aborts every guard.
        """
        for fence_stream_sid, waiter in self._dtmf_fence_waiters.values():
            if (stream_sid is None or fence_stream_sid == stream_sid) and not waiter.done():
                waiter.set_result(False)
        for guard in list(self._dtmf_guards):
            if stream_sid is None or guard.stream_sid == stream_sid:
                self._dtmf_guards.remove(guard)
                self._finish_guard(guard, "disconnected")
        if not self._dtmf_guards:
            self._clear_deferred = False
            self._hold_released.set()

    async def _flush_stale_deferred_clear(self) -> None:
        """Write a deferred clear whose guard is already gone."""
        if await self._guard_active():
            return
        if self._clear_deferred:
            await self._release_guards()

    async def _defer_clear_if_protected(self) -> bool:
        """Return True when this clear is deferred, covered, or now stale.

        Expiring an overdue guard can await writing its deferred clear; a
        clear whose stream ended or was replaced meanwhile is dropped.
        """
        stream_sid = self._stream_sid
        active = await self._guard_active()
        if self._stream_sid != stream_sid:
            return True
        if active:
            if not self._clear_deferred:
                logger.debug("Deferring Twilio clear until in-band DTMF tones finish playing")
            self._clear_deferred = True
            self._hold_released.clear()
            return True
        if self._clear_deferred and not self._dtmf_releasing:
            # The leftover deferred clear (from an aborted guard) covers this one.
            await self._release_guards()
            return True
        return False

    def _is_live_guard_token(self, token: object) -> bool:
        return any(guard is token for guard in self._dtmf_guards)

    def _dead_guard_may_send(self, guard: _ProtectedGuard) -> bool:
        """Whether a frame of a no-longer-live guard may still go out unprotected.

        A guard that ended normally (acknowledged or expired) on the
        still-current stream qualifies; its frames are then treated like
        ordinary audio. A guard that ended ``"disconnected"`` (stream stop,
        replacement ``start``, abort) or belongs to another stream rejects
        them.
        """
        if guard.stream_sid != self._stream_sid or not guard.future.done():
            return False
        if guard.future.cancelled():
            return False
        return guard.future.result() != "disconnected"

    async def _await_protected_hold(self, chunk: AudioChunk) -> bool:
        """Hold untagged outbound audio behind a deferred clear.

        Returns False when the stream ended or was replaced while held, so the
        held chunk is neither sent on a dead stream nor leaked onto a
        replacement call (gh 1103). Frames tagged with a live guard token are
        never held; frames tagged with an aborted guard's token are rejected
        so the rest of an interrupted key sequence is never sent.
        """
        token = getattr(chunk, PROTECTED_PLAYBACK_CHUNK_ATTR, None)
        if isinstance(token, _ProtectedGuard) and token.owner is self:
            if self._is_live_guard_token(token):
                return token.stream_sid == self._stream_sid
            if not self._dead_guard_may_send(token):
                # The burst's guard was aborted (stream stop, replacement
                # ``start``, forced session stop): reject the rest of the
                # burst so a partial key sequence never reaches another
                # stream (gh 1103) and the router stops sending.
                return False
        stream_sid = self._stream_sid
        while not self._hold_released.is_set() or self._clear_deferred:
            if self._stream_sid != stream_sid:
                return False
            if await self._guard_active():
                if self._clear_deferred:
                    # Restore the hold invariant before waiting: an already-set
                    # event would return at once and starve the event loop
                    # (including the receive loop that delivers the ack).
                    self._hold_released.clear()
                remaining = min(guard.deadline for guard in self._dtmf_guards) - _dtmf_clock()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._hold_released.wait(), max(0.0, remaining))
                continue
            if self._dtmf_releasing:
                # The releaser opens the hold once its last clear is written;
                # never wait on an already-set event, which would not yield.
                self._hold_released.clear()
                await self._hold_released.wait()
                continue
            await self._release_guards()
        return self._stream_sid == stream_sid

    async def _resolve_dtmf_mark(self, mark_name: str) -> None:
        """Resolve a fence waiter or a guard for an acknowledged mark."""
        fence = self._dtmf_fence_waiters.get(mark_name)
        if fence is not None:
            if not fence[1].done():
                fence[1].set_result(True)
            return
        for guard in self._dtmf_guards:
            if guard.mark_name == mark_name and guard.stream_sid == self._stream_sid:
                break
        else:
            return
        self._dtmf_guards.remove(guard)
        self._finish_guard(guard, "played")
        if not self._dtmf_guards:
            await self._release_guards()

    async def _suppress_inbound_dtmf(self) -> bool:
        if not self._config.suppress_inbound_dtmf_during_tones:
            return False
        stream_sid = self._stream_sid
        if stream_sid is None:
            return False
        if await self._guard_active() and any(
            guard.stream_sid == stream_sid for guard in self._dtmf_guards
        ):
            return True
        return _dtmf_clock() < self._dtmf_echo_suppress_until.get(stream_sid, 0.0)
