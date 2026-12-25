"""STT providers that keep one socket open for the whole call."""

from __future__ import annotations

import asyncio
import logging

from easycat.stt._websocket_base import WebSocketSTTBase

logger = logging.getLogger(__name__)


class PersistentWebSocketSTT(WebSocketSTTBase):
    """A streaming provider that uses one socket for many turns.

    A caller who starts to speak does not have to wait for a handshake, because the
    session warms the socket up before the call begins. A subclass opens the socket in
    :meth:`_open_connection`, starts each stream with :meth:`_ensure_connection`, and calls
    :meth:`_discard_connection` when the server could still answer to an older turn.
    """

    _one_socket_per_turn = False
    #: How long the handshake may take before the call goes on without it. ``None`` leaves
    #: the limit to :meth:`_open_connection`.
    _warmup_timeout_s: float | None = None

    def __init__(self, *, close_timeout: float = 2.0) -> None:
        super().__init__(close_timeout=close_timeout)
        self._closing = 0

    async def _open_connection(self) -> None:
        """Connect a new socket and make it ready for audio."""
        raise NotImplementedError

    async def _say_goodbye(self) -> None:
        """Tell the server that the call is over, if the provider has a message for that."""

    async def _discard_connection(self) -> None:
        """Close the socket. The next stream opens a new one."""
        await self._close_active_websocket(close_before_drain=True)

    async def warmup(self) -> None:
        """Open the socket before the caller speaks. A failure waits for the first stream."""
        async with self._public_lifecycle_operation():
            try:
                await asyncio.wait_for(self._ensure_connection(), self._warmup_timeout_s)
            except Exception as exc:  # noqa: BLE001 - a session starts without a warm socket too
                logger.debug("%s STT warmup skipped: %s", self._provider_log_label, exc)
                try:
                    await self._discard_connection()
                except Exception:
                    logger.debug(
                        "%s STT warmup cleanup failed", self._provider_log_label, exc_info=True
                    )

    async def _ensure_connection(self) -> None:
        """Use the open socket, or replace it when it is no longer alive."""
        if self._closing:
            raise RuntimeError(
                f"{self._provider_log_label} STT is closing; "
                "call start_stream() after aclose() returns"
            )
        ws, receiving = self._ws, self._receive_task
        if ws is not None:
            if ws.is_connected and receiving is not None and not receiving.done():
                return
            await self._discard_connection()
            # The dead socket's receive loop has ended the stream that starts now.
            self._event_queue = asyncio.Queue()
        await self._open_connection()

    async def aclose(self) -> None:
        """End the stream, then close the socket."""
        # The lock is free for a moment between the two steps. A stream that starts then
        # would use the socket that is about to close, so _ensure_connection() refuses it.
        self._closing += 1
        try:
            await self.close()
        finally:
            try:
                async with self._public_lifecycle_operation():
                    await self._say_goodbye()
                    await self._discard_connection()
            finally:
                self._closing -= 1
                await self._close_owned_runtime_scope_if_idle()
