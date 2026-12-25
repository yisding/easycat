"""The other end of an accepted WebSocket, and the messages that Twilio sends on it."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any

import websockets


class FakeSocket:
    """An open socket: it delivers *messages*, then waits until it is closed."""

    def __init__(self, *messages: str, path: str | None = None) -> None:
        self._messages = list(messages)
        self.request = SimpleNamespace(path=path) if path else None
        self.sent: list[str] = []
        self.fail_sends = False
        self.close_calls = 0
        self.closed_with: tuple[object, ...] | None = None
        self.entered = asyncio.Event()  # everything was delivered
        self.release = asyncio.Event()  # the other end leaves

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> str:
        if self._messages:
            return self._messages.pop(0)
        self.entered.set()
        await self.release.wait()
        raise StopAsyncIteration

    async def send(self, message: str) -> None:
        if self.fail_sends:
            close_frame = websockets.frames.Close(1006, "abnormal")
            raise websockets.exceptions.ConnectionClosed(close_frame, None)
        self.sent.append(message)

    async def close(self, *args: object) -> None:
        self.close_calls += 1
        self.closed_with = args
        self.release.set()


class FailsFirstClose(FakeSocket):
    async def close(self, *args: object) -> None:
        await super().close(*args)
        if self.close_calls == 1:
            raise RuntimeError("socket close failed")


def twilio_connected() -> str:
    return json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"})


def twilio_start(
    stream_sid: str = "MZ123",
    call_sid: str = "CA456",
    *,
    custom_parameters: dict[str, str] | None = None,
) -> str:
    start: dict[str, Any] = {
        "streamSid": stream_sid,
        "accountSid": "AC789",
        "callSid": call_sid,
        "tracks": ["inbound"],
        "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
    }
    if custom_parameters is not None:
        start["customParameters"] = custom_parameters
    return json.dumps(
        {"event": "start", "sequenceNumber": "1", "streamSid": stream_sid, "start": start}
    )


def twilio_media(
    mulaw: bytes,
    stream_sid: str = "MZ123",
    *,
    track: str = "inbound",
    sequence_number: str = "2",
    timestamp: str = "0",
) -> str:
    return json.dumps(
        {
            "event": "media",
            "sequenceNumber": sequence_number,
            "streamSid": stream_sid,
            "media": {
                "track": track,
                "chunk": "1",
                "timestamp": timestamp,
                "payload": base64.b64encode(mulaw).decode("ascii"),
            },
        }
    )


def twilio_dtmf(digit: str, stream_sid: str = "MZ123") -> str:
    dtmf = {"digit": digit, "track": "inbound_track"}
    return json.dumps({"event": "dtmf", "streamSid": stream_sid, "dtmf": dtmf})


def twilio_mark(name: str, stream_sid: str = "MZ123") -> str:
    return json.dumps({"event": "mark", "streamSid": stream_sid, "mark": {"name": name}})


def twilio_stop(stream_sid: str = "MZ123") -> str:
    return json.dumps({"event": "stop", "streamSid": stream_sid})
