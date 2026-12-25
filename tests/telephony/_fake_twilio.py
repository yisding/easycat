"""Twilio for tests: it places calls, and it is the other end of the audio stream of one."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from typing import Any, Self
from xml.etree import ElementTree

import websockets

from easycat.telephony.twiml import compute_twilio_webhook_signature


class FakeTwilio:
    """Stands in for ``TwilioRestOutboundClient``, and connects one call.

    ``person_answers`` takes the TwiML that the app under test answered with.
    """

    def __init__(self, auth_token: str) -> None:
        self._auth_token = auth_token
        self._stream: websockets.ClientConnection | None = None
        self._listening: asyncio.Task[None] | None = None
        #: The requests that placed a call. The first of them is call ``CA1``.
        self.dialled: list[dict[str, Any]] = []
        self.answers_a_dial_after_s = 0.0
        #: The sound that the other person has heard.
        self.heard = b""
        #: Twilio ends a call when the app closes its audio stream.
        self.call_is_over = asyncio.Event()

    # ── Twilio's REST client: ``client.calls.create(...).sid`` ───

    @property
    def calls(self) -> Self:
        return self

    def create(self, **request: Any) -> SimpleNamespace:
        self.dialled.append(request)
        call_sid = f"CA{len(self.dialled)}"
        time.sleep(self.answers_a_dial_after_s)
        return SimpleNamespace(sid=call_sid)

    # ── What the other person does ───────────────────────────────

    async def person_answers(self, call_sid: str, twiml: str, *, port: int) -> None:
        """Open the audio stream that the TwiML asks for."""
        stream = ElementTree.fromstring(twiml).find("./Connect/Stream")
        assert stream is not None, twiml
        signature = compute_twilio_webhook_signature(
            auth_token=self._auth_token, url=stream.attrib["url"], params=[]
        )
        self._stream = await websockets.connect(
            f"ws://127.0.0.1:{port}", additional_headers={"X-Twilio-Signature": signature}
        )
        await self._send(event="connected", protocol="Call", version="1.0.0")
        await self._send(
            event="start",
            sequenceNumber="1",
            start={
                "accountSid": "ACtest",
                "callSid": call_sid,
                "streamSid": "MZ1",
                "tracks": ["inbound"],
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
                "customParameters": {each.attrib["name"]: each.attrib["value"] for each in stream},
            },
        )
        self._listening = asyncio.create_task(self._listen())

    async def person_hangs_up(self) -> None:
        if self._stream is not None and self._listening is not None:
            await self._stream.close()
            await self._listening

    async def _listen(self) -> None:
        assert self._stream is not None
        async for text in self._stream:
            message = json.loads(text)
            if message["event"] == "media":
                self.heard += base64.b64decode(message["media"]["payload"])
            elif message["event"] == "mark":
                await self._send(event="mark", mark=message["mark"])
        self.call_is_over.set()

    async def _send(self, **message: Any) -> None:
        assert self._stream is not None
        await self._stream.send(json.dumps({**message, "streamSid": "MZ1"}))
