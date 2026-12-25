"""Lets the WebSocket of a FastAPI or Starlette route carry a call."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from starlette.websockets import WebSocketDisconnect, WebSocketState
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close, CloseCode

if TYPE_CHECKING:
    from starlette.websockets import WebSocket

_NORMAL_CODES = (CloseCode.NORMAL_CLOSURE, CloseCode.GOING_AWAY, CloseCode.NO_STATUS_RCVD)


class StarletteSocket:
    """The part of a ``websockets`` connection that the WebSocket transport uses.

    It speaks through a Starlette socket, and reports the end of the connection the way
    ``websockets`` does, so the transport is the same for both.
    """

    def __init__(self, socket: WebSocket) -> None:
        #: The transport offers this as ``transport.request``, for its headers.
        self.request = socket
        self._socket = socket
        self._accepting = asyncio.Lock()

    async def send(self, message: str | bytes) -> None:
        """Send a text or a binary message. Accepts the caller first if nobody has yet."""
        try:
            async with self._accepting:
                if self._socket.application_state is WebSocketState.CONNECTING:
                    await self._socket.accept()
            if isinstance(message, str):
                await self._socket.send_text(message)
            else:
                await self._socket.send_bytes(message)
        except WebSocketDisconnect as error:
            raise ConnectionClosedError(None, None) from error
        except RuntimeError as error:
            if self._is_open():
                raise
            raise ConnectionClosedOK(None, None) from error

    async def __aiter__(self) -> AsyncIterator[str | bytes]:
        """Yield each message, until the caller leaves. Raise if the connection broke."""
        while self._socket.client_state is not WebSocketState.DISCONNECTED:
            message = await self._socket.receive()
            if message["type"] == "websocket.disconnect":
                code = message.get("code", CloseCode.NO_STATUS_RCVD)
                if code not in _NORMAL_CODES:
                    raise ConnectionClosedError(Close(code, message.get("reason") or ""), None)
                return
            data = message.get("bytes")
            yield message["text"] if data is None else data

    async def close(self, code: int = CloseCode.NORMAL_CLOSURE) -> None:
        """Hang up, unless the connection is closed already."""
        if self._is_open():
            await self._socket.close(code)

    def _is_open(self) -> bool:
        states = (self._socket.client_state, self._socket.application_state)
        return WebSocketState.DISCONNECTED not in states
