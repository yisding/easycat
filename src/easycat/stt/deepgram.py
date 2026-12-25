"""Deepgram streaming STT provider — real-time WebSocket transcription."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

from easycat._internal.extras import make_version_info
from easycat._internal.numeric import require_positive_number
from easycat._internal.task_scope import RuntimeScope
from easycat.audio.convert import PCM16StreamResampler
from easycat.audio.format import AudioChunk
from easycat.events import STTEvent, STTEventType
from easycat.stt._persistent_base import PersistentWebSocketSTT
from easycat.stt._websocket_base import _RECEIVE_TASK
from easycat.stt.base import (
    _STT_RECEIVE_FINISH_POLICY,
    _STT_RUNTIME_CANCEL_POLICY,
    word_timestamps_from_words,
)

logger = logging.getLogger(__name__)

_KEEPALIVE_TASK = "deepgram_keepalive"


@dataclass
class DeepgramSTTConfig:
    """Settings for Deepgram speech-to-text."""

    api_key: str = field(default="", repr=False)
    model: str = "nova-2"
    language: str = "en"
    sample_rate: int = 16000
    punctuate: bool = True
    interim_results: bool = True
    smart_format: bool = False
    base_url: str = "wss://api.deepgram.com/v1/listen"
    # Deepgram closes an idle streaming socket after 10 seconds. Its documented
    # recommendation is one text-frame KeepAlive every 3-5 seconds.
    keepalive_interval_s: float = 4.0
    # A session does not wait longer for the warm-up. The first turn then connects by itself.
    warmup_timeout_s: float = 5.0
    # How long to wait for the final of a turn. After that the latest partial is the final,
    # and the next turn gets a new socket.
    final_transcript_timeout_s: float = 2.0
    # Optional WebSocket factory override for testing.
    # Signature: async (url, **kwargs) -> connection
    ws_connect: Any = field(default=None, repr=False)
    # Optional EventBus for reconnect observability
    event_bus: Any = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for name in (
            "keepalive_interval_s",
            "warmup_timeout_s",
            "final_transcript_timeout_s",
        ):
            require_positive_number(f"DeepgramSTTConfig.{name}", getattr(self, name))

    @property
    def is_flux(self) -> bool:
        """Whether this is a Flux model, which speaks another protocol than Nova."""
        return self.model.lower().startswith("flux")

    @property
    def ends_turns(self) -> bool:
        """Whether the server decides when the caller's turn is over."""
        return self.is_flux


class DeepgramSTT(PersistentWebSocketSTT):
    """Real-time streaming STT using Deepgram WebSocket API.

    Nova keeps one warmed WebSocket across logical turns, delimiting each turn
    with ``Finalize`` and sending Deepgram ``KeepAlive`` text frames while idle.
    Flux opens one socket per turn, because its v2 endpoint has no ``Finalize``
    message that could end a turn without closing the connection.
    """

    _provider_error_name = "deepgram"
    _provider_log_label = "Deepgram"
    _provider_name = "deepgram_stt"

    def __init__(self, config: DeepgramSTTConfig) -> None:
        super().__init__(close_timeout=5.0)
        self._one_socket_per_turn = config.is_flux
        self._warmup_timeout_s = config.warmup_timeout_s
        self._config = config
        self._keepalive_task: asyncio.Task[None] | None = None
        self._final_received: asyncio.Event | None = None
        self._audio_epoch = 0
        self._finalize_seq = 0
        self._pending_finalizes: deque[tuple[int, int]] = deque()
        self._finalized_epoch = 0
        self._final_wait_sequence: int | None = None
        # Deepgram confirmed a ``Finalize`` without its transcript, which may still come. The
        # socket must not serve the next turn until it did.
        self._bare_finalize_ack_pending = False
        self._audio_resampler = PCM16StreamResampler(config.sample_rate)

    def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach provider work, preserving a pre-warmed keepalive task."""
        current = self._runtime_scope
        keepalive = self._keepalive_task
        if (
            current is None
            or current.parent is parent
            or not self._owns_runtime_scope
            or keepalive is None
            or keepalive.done()
        ):
            super().set_runtime_scope(parent, name=name)
            return

        receive = self._receive_task
        current_tasks = current.tasks()
        if keepalive not in current_tasks or (
            receive is not None and not receive.done() and receive not in current_tasks
        ):
            raise RuntimeError("Cannot reattach unowned Deepgram runtime work")

        task_members = [
            (_KEEPALIVE_TASK, keepalive, _STT_RUNTIME_CANCEL_POLICY),
        ]
        if receive is not None and receive in current_tasks:
            task_members.insert(0, (_RECEIVE_TASK, receive, _STT_RECEIVE_FINISH_POLICY))
        movable_tasks = {task for _, task, _ in task_members}
        if any(task not in movable_tasks for task in current_tasks):
            raise RuntimeError("Cannot reattach active Deepgram runtime work")

        # Validate loop affinity before registering the child so an off-loop
        # caller cannot leave a duplicate child behind after a failed attach.
        running_loop = asyncio.get_running_loop()
        if any(task.get_loop() is not running_loop for task in movable_tasks):
            raise RuntimeError("Cannot reattach Deepgram runtime work from another event loop")
        attached = parent.create_child(name)
        added: list[asyncio.Task[None]] = []
        try:
            for task_name, task, policy in task_members:
                attached.add_task(task_name, task, policy=policy)
                added.append(task)
        except BaseException:
            for task in added:
                attached.discard(task)
            raise
        for task in added:
            current.discard(task)
        self._runtime_scope = attached
        self._owns_runtime_scope = False

    async def warmup(self) -> None:
        if not self._config.is_flux:
            await super().warmup()

    async def _on_start(self) -> None:
        self._audio_resampler.reset()
        self._reset_transcript()
        self._final_received = None
        self._final_wait_sequence = None
        self._bare_finalize_ack_pending = False
        if not self._config.is_flux:
            await self._ensure_connection()
            return
        self._pending_finalizes.clear()
        await self._open_connection()

    async def _open_connection(self) -> None:
        url = self._build_url()
        headers = {"Authorization": f"Token {self._config.api_key}"}
        await self._connect_websocket(
            url=url,
            headers=headers,
            connect_fn=self._config.ws_connect,
            on_reconnect=self._on_persistent_reconnect,
        )

    async def _on_persistent_reconnect(self) -> None:
        """Close the turn of the lost connection.

        The new one will never confirm a ``Finalize`` that was sent on the old one, so that must
        not keep the next ``Finalize`` from being sent.
        """
        had_unfinalized_audio = (
            self._audio_epoch > self._finalized_epoch
            or bool(self._pending_finalizes)
            or self._bare_finalize_ack_pending
        )
        self._audio_resampler.reset()
        self._pending_finalizes.clear()
        self._final_wait_sequence = None
        self._bare_finalize_ack_pending = False
        self._finalized_epoch = self._audio_epoch

        if had_unfinalized_audio:
            logger.warning(
                "Deepgram reconnected with unfinalized audio; containing the "
                "prior socket epoch before continuing"
            )
        self._keep_words_after_drop(
            server_ends_turn=self._config.is_flux, wait_s=self._config.final_transcript_timeout_s
        )

        # Wakes an ``end_stream`` that waits for the lost connection. It sends a new Finalize
        # when audio has gone to the new one.
        if self._final_received is not None:
            self._final_received.set()

    async def _ensure_connection(self) -> None:
        await super()._ensure_connection()
        self._ensure_keepalive_task()

    def _ensure_keepalive_task(self) -> None:
        task = self._keepalive_task
        if task is not None and not task.done():
            return
        scope = self._ensure_runtime_scope()
        if task is not None:
            scope.discard(task)
        self._keepalive_task = scope.create_task(
            _KEEPALIVE_TASK,
            self._keepalive_loop(),
            task_name=_KEEPALIVE_TASK,
            policy=_STT_RUNTIME_CANCEL_POLICY,
        )

    async def _keepalive_loop(self) -> None:
        try:
            while self._ws is not None:
                await asyncio.sleep(self._config.keepalive_interval_s)
                # Audio itself keeps an active stream alive. Send the
                # application-level text control only between logical turns.
                if self._running or self._ws is None:
                    continue
                if not await self._send_json_control(
                    {"type": "KeepAlive"}, label="Deepgram KeepAlive"
                ):
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("Deepgram KeepAlive loop stopped", exc_info=True)

    async def _cancel_keepalive(self) -> None:
        self._keepalive_task = None
        scope = self._runtime_scope
        if scope is None:
            return
        await scope.cancel_and_drain(_KEEPALIVE_TASK)

    async def _discard_connection(self) -> None:
        self._audio_resampler.reset()
        await self._cancel_keepalive()
        await super()._discard_connection()
        self._pending_finalizes.clear()
        self._bare_finalize_ack_pending = False
        # Nothing more can come for the audio of this socket.
        self._finalized_epoch = self._audio_epoch

    async def _on_audio(self, chunk: AudioChunk) -> None:
        await self._append_audio(
            self._audio_resampler.process(chunk.data, chunk.format.sample_rate)
        )

    async def _append_audio(self, data: bytes) -> None:
        if not data:
            return
        await self._send_ws(data)
        self._audio_epoch += 1

    async def _flush_audio_resampler(self) -> None:
        if not self._connection_is_lost:
            await self._append_audio(self._audio_resampler.finish())

    async def _on_commit_segment(self) -> bool:
        # Flux ends turns by itself, and has no Finalize message.
        if self._config.is_flux:
            return False
        await self._flush_audio_resampler()
        return await self._send_finalize() is not None

    async def _send_finalize(self, *, wait_for_ack: bool = False) -> int | None:
        # One Finalize at a time: the answer does not say which one it belongs to.
        if self._pending_finalizes:
            sequence, _ = self._pending_finalizes[-1]
            if wait_for_ack:
                self._final_wait_sequence = sequence
            return sequence

        # Reserve the sequence before sending: the receive loop can process a
        # very fast acknowledgment while ``ws.send`` is still yielding.
        self._finalize_seq += 1
        sequence = self._finalize_seq
        self._pending_finalizes.append((sequence, self._audio_epoch))
        if wait_for_ack:
            self._final_wait_sequence = sequence
        sent = await self._send_json_control({"type": "Finalize"}, label="Deepgram Finalize")
        if not sent:
            if self._pending_finalizes and self._pending_finalizes[-1][0] == sequence:
                self._pending_finalizes.pop()
            if self._final_wait_sequence == sequence:
                self._final_wait_sequence = None
            return None
        return sequence

    async def _on_end(self) -> None:
        await self._flush_audio_resampler()
        if not self._config.is_flux:
            await self._finish_persistent_turn()
            return
        await self._say_goodbye()
        await self._close_active_websocket()

    async def _finish_persistent_turn(self) -> None:
        # A pause-triggered commit may already have finalized every audio frame.
        # In that common case there is nothing to flush; keep the socket warm.
        while self._audio_epoch > self._finalized_epoch:
            final_received = asyncio.Event()
            self._final_received = final_received
            wait_sequence = await self._send_finalize(wait_for_ack=True)
            if wait_sequence is None:
                self._final_received = None
                await self._discard_connection()
                return
            try:
                await asyncio.wait_for(
                    final_received.wait(), timeout=self._config.final_transcript_timeout_s
                )
            except TimeoutError:
                logger.warning(
                    "Timed out after %.1fs waiting for Deepgram Finalize; "
                    "draining the stale socket and reconnecting next turn",
                    self._config.final_transcript_timeout_s,
                )
                await self._discard_connection()
                return
            finally:
                if self._final_received is final_received:
                    self._final_received = None
                    self._final_wait_sequence = None
        if self._bare_finalize_ack_pending:
            # The transcript may still come, and would end up in the next turn.
            logger.warning(
                "Deepgram acknowledged Finalize without a transcript; draining "
                "the socket and reconnecting so the late final cannot cross "
                "the turn boundary"
            )
            await self._discard_connection()

    async def _say_goodbye(self) -> None:
        if self._ws is None:
            return
        # The server sends the results it still has, and then it hangs up.
        self._ws.expect_peer_close()
        await self._send_json_control({"type": "CloseStream"}, label="CloseStream")

    def _handle_json_message(self, msg: dict[str, Any]) -> None:
        # The answer to a Finalize can be this field alone, so look at it before anything else.
        if msg.get("from_finalize") is True:
            self._handle_finalize_ack(results_shaped=msg.get("type") == "Results")
        msg_type = msg.get("type", "")
        if msg_type == "Error":
            self._emit_provider_error_from_message(msg, detail=msg.get("description"))
            return
        if self._config.is_flux:
            self._handle_flux_message(msg_type, msg)
            return
        if msg_type == "Results":
            self._handle_results_message(msg)

    def _handle_finalize_ack(self, *, results_shaped: bool) -> None:
        """Advance the oldest pending Finalize and release its matching waiter."""
        if results_shaped and self._bare_finalize_ack_pending:
            # This is the transcript of the Finalize that was confirmed without one.
            self._bare_finalize_ack_pending = False
            return
        if not self._pending_finalizes:
            return
        sequence, finalize_epoch = self._pending_finalizes.popleft()
        if not results_shaped and finalize_epoch > self._finalized_epoch:
            self._bare_finalize_ack_pending = True
        self._finalized_epoch = max(self._finalized_epoch, finalize_epoch)
        if (
            self._final_received is not None
            and self._final_wait_sequence is not None
            and sequence >= self._final_wait_sequence
        ):
            self._final_received.set()

    def _handle_results_message(self, msg: dict[str, Any]) -> None:
        """Parse one Nova Results frame and advance finalize bookkeeping."""
        channel = msg.get("channel", {})
        alternatives = channel.get("alternatives", [])
        if not alternatives:
            return

        best = alternatives[0]
        transcript = best.get("transcript", "")
        is_final = bool(msg.get("is_final", False))
        if not transcript:
            if is_final:
                self._latest_partial = None  # The provider took the words back.
            return

        report = self._report_final if is_final else self._report_partial
        report(
            STTEvent(
                type=STTEventType.FINAL if is_final else STTEventType.PARTIAL,
                text=transcript,
                confidence=best.get("confidence"),
                language=self._config.language,
                word_timestamps=word_timestamps_from_words(best.get("words")),
            )
        )

    def _handle_flux_message(self, msg_type: str, msg: dict[str, Any]) -> None:
        if msg_type != "TurnInfo":
            return

        transcript = msg.get("transcript", "")
        if not transcript:
            return

        is_final = msg.get("event") == "EndOfTurn"
        report = self._report_final if is_final else self._report_partial
        report(
            STTEvent(
                type=STTEventType.FINAL if is_final else STTEventType.PARTIAL,
                text=transcript,
                confidence=msg.get("end_of_turn_confidence") if is_final else None,
                language=self._config.language,
                word_timestamps=word_timestamps_from_words(msg.get("words")),
            )
        )

    def _build_url(self) -> str:
        params = {
            "model": self._config.model,
            "encoding": "linear16",
            "sample_rate": str(self._config.sample_rate),
        }
        if self._config.is_flux:
            base_url = _flux_base_url(self._config.base_url)
        else:
            base_url = self._config.base_url
            params.update(
                {
                    "language": self._config.language,
                    # WebSocketSTTBase normalizes streaming payloads to mono.
                    "channels": "1",
                    "punctuate": str(self._config.punctuate).lower(),
                    "interim_results": str(self._config.interim_results).lower(),
                    "smart_format": str(self._config.smart_format).lower(),
                }
            )
        return f"{base_url}?{urlencode(params)}"

    def version_info(self) -> dict[str, str]:
        return make_version_info(
            "deepgram",
            model=self._config.model,
            api_version="v2" if self._config.is_flux else "v1",
            package="websockets",
        )


def _flux_base_url(base_url: str) -> str:
    if base_url.endswith("/v1/listen"):
        return f"{base_url[: -len('/v1/listen')]}/v2/listen"
    return base_url
