"""The phone company's end of a Twilio media stream, for tests that run the real transport."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from easycat.transports.twilio import mulaw_to_pcm16


class TwilioSocket:
    """Accepted Twilio socket fed from a queue; echoes marks like Twilio."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def __aiter__(self) -> TwilioSocket:
        return self

    async def __anext__(self) -> str:
        message = await self.inbox.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def send(self, message: str) -> None:
        frame = json.loads(message)
        self.sent.append(frame)
        if frame["event"] == "mark":
            # Twilio echoes a mark once the audio queued before it has played.
            self.inbox.put_nowait(
                json.dumps(
                    {
                        "event": "mark",
                        "streamSid": frame["streamSid"],
                        "mark": {"name": frame["mark"]["name"]},
                    }
                )
            )

    async def close(self, *_args: object) -> None:
        self.closed = True
        self.inbox.put_nowait(None)

    def push(self, payload: dict[str, Any]) -> None:
        self.inbox.put_nowait(json.dumps(payload))

    def events(self) -> list[str]:
        return [
            f"mark:{frame['mark']['name']}" if frame["event"] == "mark" else frame["event"]
            for frame in self.sent
        ]

    def media_pcm(self, frames: list[dict[str, Any]] | None = None) -> bytes:
        source = self.sent if frames is None else frames
        payload = b"".join(
            base64.b64decode(frame["media"]["payload"])
            for frame in source
            if frame["event"] == "media"
        )
        return mulaw_to_pcm16(payload, target_rate=8000)

    def stream_sids(self) -> set[str]:
        return {frame["streamSid"] for frame in self.sent}


CALL_START = {
    "event": "start",
    "sequenceNumber": "1",
    "streamSid": "MZ1",
    "start": {"streamSid": "MZ1", "callSid": "CA1", "tracks": ["inbound"]},
}
