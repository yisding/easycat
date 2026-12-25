"""A client that speaks to the WebSocket server over a real socket, and keeps what comes back."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Self

import websockets
from websockets.asyncio.client import ClientConnection


@dataclass
class WSVoiceClient:
    """Send PCM16 frames and JSON messages, and collect those of the server."""

    url: str
    _ws: ClientConnection | None = field(default=None, init=False, repr=False)
    _recv_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _inbound_binary: list[bytes] = field(default_factory=list, init=False)
    _inbound_json: list[dict[str, Any]] = field(default_factory=list, init=False)
    first_binary_ts: float | None = field(default=None, init=False)
    open_timeout: float = 30.0
    connect_attempts: int = 2
    connect_retry_delay_s: float = 0.25

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.close()

    async def connect(self) -> None:
        last_error: Exception | None = None
        for attempt in range(1, self.connect_attempts + 1):
            try:
                self._ws = await websockets.connect(
                    self.url,
                    max_size=None,
                    open_timeout=self.open_timeout,
                )
                self._recv_task = asyncio.create_task(self._recv_loop())
                return
            except Exception as exc:
                last_error = exc
                if attempt >= self.connect_attempts:
                    break
                await asyncio.sleep(self.connect_retry_delay_s)
        assert last_error is not None
        raise last_error

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if isinstance(msg, (bytes, bytearray)):
                    if self.first_binary_ts is None:
                        self.first_binary_ts = time.monotonic()
                    self._inbound_binary.append(bytes(msg))
                else:
                    try:
                        parsed = json.loads(msg)
                    except json.JSONDecodeError:
                        continue
                    self._inbound_json.append(parsed)
        except (
            websockets.exceptions.ConnectionClosed,
            asyncio.CancelledError,
        ):
            pass

    async def negotiate_config(self, *, sample_rate: int) -> None:
        """Send the client-config control message."""
        assert self._ws is not None
        await self._ws.send(json.dumps({"type": "config", "sample_rate": sample_rate}))

    async def wait_for_ready(self, *, timeout: float = 5.0) -> dict[str, Any]:
        """Wait until the server sends ``{"type": "ready"}``."""
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            for msg in self._inbound_json:
                if msg.get("type") == "ready":
                    return msg
            now = asyncio.get_event_loop().time()
            if now >= deadline:
                raise TimeoutError("no ready message received")
            await asyncio.sleep(0.02)

    async def send_binary(self, data: bytes) -> None:
        assert self._ws is not None
        await self._ws.send(data)

    async def send_pcm_realtime(
        self,
        pcm: bytes,
        *,
        sample_rate: int,
        chunk_ms: int = 20,
    ) -> None:
        """Stream PCM16 with real-time pacing (the pipeline expects it)."""
        assert self._ws is not None
        bytes_per_ms = int((sample_rate * 2) / 1000)
        chunk_size = bytes_per_ms * chunk_ms
        if chunk_size <= 0:
            chunk_size = 320
        for i in range(0, len(pcm), chunk_size):
            await self._ws.send(pcm[i : i + chunk_size])
            await asyncio.sleep(chunk_ms / 1000.0)

    async def send_silence(self, *, seconds: float, sample_rate: int) -> None:
        await self.send_pcm_realtime(
            bytes(int(seconds * sample_rate) * 2), sample_rate=sample_rate
        )

    async def send_json(self, obj: dict[str, Any]) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps(obj))

    async def collect_outbound(
        self,
        *,
        min_bytes: int = 1,
        timeout: float = 15.0,
    ) -> bytes:
        """Wait until at least ``min_bytes`` of binary data has arrived."""
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            total = sum(len(b) for b in self._inbound_binary)
            if total >= min_bytes:
                break
            if asyncio.get_event_loop().time() >= deadline:
                raise TimeoutError(f"only {total} bytes received (wanted {min_bytes})")
            await asyncio.sleep(0.05)
        return b"".join(self._inbound_binary)

    async def drain_until_silent(
        self,
        *,
        idle_for_s: float = 1.5,
        max_wait_s: float = 60.0,
    ) -> bytes:
        """Collect audio until none has come for ``idle_for_s``, at most ``max_wait_s`` in all."""
        last_size = 0
        last_change = asyncio.get_event_loop().time()
        start = last_change
        while True:
            now = asyncio.get_event_loop().time()
            size = sum(len(b) for b in self._inbound_binary)
            if size != last_size:
                last_size = size
                last_change = now
            if size > 0 and (now - last_change) >= idle_for_s:
                break
            if (now - start) >= max_wait_s:
                break
            await asyncio.sleep(0.1)
        return b"".join(self._inbound_binary)

    def control_messages(self) -> list[dict[str, Any]]:
        return list(self._inbound_json)

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: S110
                pass
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except (asyncio.CancelledError, Exception):  # noqa: S110
                pass
