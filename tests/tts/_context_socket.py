"""A server for Cartesia and ElevenLabs, which speak several texts at once over one socket."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from easycat.events import TTSEventType
from easycat.tts.cartesia import CartesiaTTS, CartesiaTTSConfig
from easycat.tts.elevenlabs import ElevenLabsTTS, ElevenLabsTTSConfig

DROP = object()
"""In an answer: the connection ends here."""
RECONNECT = object()
"""In an answer: the connection drops here, and a new one takes its place."""


@dataclass(frozen=True)
class Dialect:
    """How one provider writes the frames that both of them have."""

    name: str
    make: Callable[..., Any]
    context_key: str
    text_key: str
    ends_request: Callable[[dict[str, Any]], bool]
    audio: Callable[[bytes], dict[str, Any]]
    done: dict[str, Any]
    cancel: dict[str, Any]


def _base64(audio: bytes) -> str:
    return base64.b64encode(audio).decode()


CARTESIA = Dialect(
    name="cartesia",
    make=lambda **settings: CartesiaTTS(CartesiaTTSConfig(api_key="k", **settings)),
    context_key="context_id",
    text_key="transcript",
    ends_request=lambda frame: "transcript" in frame,
    audio=lambda audio: {"type": "chunk", "data": _base64(audio), "done": False},
    done={"type": "done", "done": True},
    cancel={"cancel": True},
)
ELEVENLABS = Dialect(
    name="elevenlabs",
    make=lambda **settings: ElevenLabsTTS(ElevenLabsTTSConfig(api_key="k", **settings)),
    context_key="contextId",
    text_key="text",
    ends_request=lambda frame: frame.get("text") == "",
    audio=lambda audio: {"audio": _base64(audio)},
    done={"isFinal": True},
    cancel={"close_context": True},
)


class ContextSocket:
    """Gives the first request the first of *answers*, and so on. The last one is repeated.

    A frame of an answer goes to the context that asked when it is a dict. A string or bytes
    are sent as they are.
    """

    last_drop = None

    def __init__(
        self, dialect: Dialect, *answers: Iterable[Any], connect: Callable[..., Any] | None = None
    ) -> None:
        self.dialect = dialect
        self.answers = [list(answer) for answer in answers]
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._connect = connect
        self._frames: asyncio.Queue[Any] = asyncio.Queue()
        self._on_reconnect: Any = None

    async def connect(self) -> None:
        if self._connect is not None:
            await self._connect()

    async def send(self, message: str) -> None:
        frame = json.loads(message)
        self.sent.append(frame)
        if self.dialect.ends_request(frame):
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            self.push(frame["context_id"], *answer)

    def push(self, context_id: str, *frames: Any) -> None:
        for frame in frames:
            if isinstance(frame, dict):
                frame = json.dumps(frame | {self.dialect.context_key: context_id})
            self._frames.put_nowait(frame)

    def contexts(self) -> dict[str, str]:
        """The context of each text that the server was asked to say."""
        return {
            frame[self.dialect.text_key]: frame["context_id"]
            for frame in self.sent
            if str(frame.get(self.dialect.text_key, "")).strip()
        }

    def cancelled(self) -> list[str]:
        """The contexts that the client has cancelled."""
        return [
            frame["context_id"]
            for frame in self.sent
            if frame == {"context_id": frame.get("context_id"), **self.dialect.cancel}
        ]

    async def recv_iter(self) -> AsyncIterator[str | bytes]:
        while (frame := await self._frames.get()) is not DROP:
            if frame is RECONNECT:
                await self._on_reconnect()
            else:
                yield frame

    async def close(self) -> None:
        self.closed = True
        self._frames.put_nowait(DROP)


@asynccontextmanager
async def speaking(dialect: Dialect, *sockets: ContextSocket, **settings: Any) -> Any:
    """A provider that gets the next of *sockets* each time it builds one, and no more."""
    provider = dialect.make(**settings)
    remaining = iter(sockets)

    def build(on_reconnect: Any) -> ContextSocket:
        socket = next(remaining, None)
        assert socket is not None, "the provider built more sockets than expected"
        socket._on_reconnect = on_reconnect
        return socket

    provider._build_multi_ws = build
    try:
        yield provider
    finally:
        await provider.close()


async def say(provider: Any, text: str = "hello") -> bytes:
    """All the audio of *text*. A text that does not end is an error, not a test that hangs."""
    async with asyncio.timeout(2):
        return b"".join(
            [
                event.audio.data
                async for event in provider.synthesize(text)
                if event.type == TTSEventType.AUDIO
            ]
        )
