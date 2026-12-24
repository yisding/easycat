"""Chapter 10: Watch a phone call from Twilio's side of the wire.

EasyCat's real Twilio transport talks over a real local WebSocket to a small
stand-in for Twilio, which plays audio at the speed a phone does. You need no
account, key, or phone. The caller and the voice are scripted.

Dependencies:
    uv sync --group dev

Run:
    uv run python docs/using-easycat/10-telephony/one_call.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass, field

import websockets

from easycat import (
    AudioIn,
    EasyConfig,
    SessionActions,
    VADStartSpeaking,
    VADStopSpeaking,
    create_session,
)
from easycat.stubs import ScriptedSTT, ScriptedTTS, ScriptedVAD
from easycat.telephony import TwilioSessionActionConfig, TwilioSessionActionExecutor
from easycat.transports import TwilioConnectionTransport, TwilioTransportConfig
from easycat.turn_manager import TurnManagerConfig

FRAME_S = 0.02
FRAMES = {"answer": 250, "goodbye": 150}  # five seconds and three seconds of speech
SPEEDS = {"as fast as it plays": 1, "4 times faster": 4, "all at once": None}


@dataclass
class Twilio:
    """Holds the audio EasyCat sends and plays it at normal speed."""

    received_s: float = 0.0
    first_frame_at: float | None = None
    last_frame_at: float = 0.0
    thrown_away_s: float | None = None
    hung_up_at: float | None = None
    frame_inside_easycat: int = 0  # bytes
    silent_at: float = field(default_factory=time.monotonic)  # when the buffer runs out

    @property
    def unplayed_s(self) -> float:
        return max(0.0, self.silent_at - time.monotonic())

    def receive(self, message: dict) -> None:
        if message["event"] == "media":
            self.received_s += FRAME_S
            self.last_frame_at = time.monotonic()
            self.first_frame_at = self.first_frame_at or self.last_frame_at
            self.silent_at = max(self.silent_at, self.last_frame_at) + FRAME_S
        elif message["event"] == "clear":
            self.thrown_away_s = self.unplayed_s
            self.silent_at = time.monotonic()

    # EasyCat hangs up through Twilio's REST client: client.calls(sid).update(...)
    def calls(self, _call_sid: str) -> Twilio:
        return self

    def update(self, **_change: str) -> None:
        self.hung_up_at = time.monotonic()


class Desk:
    """Answers. For the goodbye it also asks EasyCat to hang up."""

    def __init__(self, scene: str, actions: SessionActions) -> None:
        self.scene = scene
        self.actions = actions

    async def run(self, _text: str) -> str:
        if self.scene == "goodbye":
            self.actions.end_call(reason="caller is done")
        return "Here is what I have for you."


class Voice(ScriptedTTS):
    """A TTS that makes sound faster than it is played, as real ones do."""

    def __init__(self, frames: int, speed: int | None) -> None:
        super().__init__(frames)
        self.speed = speed

    async def synthesize(self, payload):
        async for event in super().synthesize(payload):
            if self.speed:
                await asyncio.sleep(FRAME_S / self.speed)
            yield event


class Ears(ScriptedVAD):
    """The caller asks something at frame 3 and speaks again at frame 40."""

    heard = 0

    async def process(self, _chunk):
        self.heard += 1
        if self.heard in (3, 40):
            yield VADStartSpeaking()
        elif self.heard == 12:
            yield VADStopSpeaking()


async def answer_the_phone(socket, scene: str, speed: int | None, twilio: Twilio) -> None:
    """What your server does for one call."""
    transport = TwilioConnectionTransport(
        socket, config=TwilioTransportConfig(unsafe_allow_no_auth=True)
    )
    await transport.wait_for_start(timeout_s=3)
    actions = SessionActions()
    session = create_session(
        EasyConfig.phone(
            transport=transport,
            agent=Desk(scene, actions),
            stt=ScriptedSTT("hello"),
            tts=Voice(FRAMES[scene], speed),
            vad=Ears(),
            turn_taking=TurnManagerConfig(end_of_turn_silence_ms=1),
            session_actions=actions,
            action_executors=[
                TwilioSessionActionExecutor(TwilioSessionActionConfig(client=twilio))
            ],
            debug="off",
        )
    )

    def note_frame(event: AudioIn) -> None:
        twilio.frame_inside_easycat = max(twilio.frame_inside_easycat, len(event.chunk.data))

    session.subscribe_event(AudioIn, note_frame)
    async with session:  # until the caller or the bot hangs up
        endings = [
            asyncio.create_task(socket.wait_closed()),
            asyncio.create_task(session.wait_closed()),
        ]
        await asyncio.wait(endings, return_when=asyncio.FIRST_COMPLETED)


def media_message() -> str:
    """20 ms of caller audio, exactly as Twilio sends it."""
    payload = base64.b64encode(b"\xff" * 160).decode()  # 0xff is silence in mu-law
    return json.dumps({"event": "media", "streamSid": "MZ1", "media": {"payload": payload}})


async def one_call(scene: str, speed: int | None) -> Twilio:
    twilio = Twilio()

    async def serve(socket) -> None:
        await answer_the_phone(socket, scene, speed, twilio)

    async with websockets.serve(serve, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}", proxy=None) as line:

            async def play() -> None:
                async for raw in line:
                    message = json.loads(raw)
                    twilio.receive(message)
                    if message["event"] == "mark":  # "tell me when you have played this far"
                        asyncio.get_running_loop().call_later(
                            twilio.unplayed_s, lambda reply=raw: echoes.put_nowait(reply)
                        )

            async def echo() -> None:
                while True:
                    await line.send(await echoes.get())

            echoes: asyncio.Queue[str] = asyncio.Queue()
            await line.send(
                json.dumps(
                    {
                        "event": "start",
                        "streamSid": "MZ1",
                        "start": {
                            "streamSid": "MZ1",
                            "callSid": "CA1",
                            "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000},
                        },
                    }
                )
            )
            workers = [asyncio.create_task(play()), asyncio.create_task(echo())]
            try:
                for _ in range(60 if scene == "answer" else 220):
                    await line.send(media_message())
                    await asyncio.sleep(FRAME_S)
            except websockets.ConnectionClosed:
                pass  # EasyCat hung up
            for worker in workers:
                worker.cancel()
    return twilio


async def main() -> None:
    answers = {label: await one_call("answer", speed) for label, speed in SPEEDS.items()}
    print("20 ms of the caller's voice")
    print(f"  from Twilio     {media_message()[:66]}...")
    print("                  160 bytes once decoded: 8000 samples a second, 8 bits each")
    inside = answers["all at once"].frame_inside_easycat
    print(f"  inside EasyCat  {inside} bytes: 16000 samples a second, 16 bits each")

    print("\nThe caller interrupts about half a second into a five-second answer")
    for label, twilio in answers.items():
        outcome = "no clear: the answer was over"
        if twilio.thrown_away_s is not None:
            outcome = f"clear threw away {twilio.thrown_away_s:.1f} s"
        print(f"  voice made {label:<21}sent {twilio.received_s:.1f} s, {outcome}")

    print("\nThe bot says a three-second goodbye and hangs up")
    for label, speed in SPEEDS.items():
        twilio = await one_call("goodbye", speed)
        began = twilio.first_frame_at
        outcome = "did not hang up"
        if twilio.hung_up_at is not None:
            cut_off_s = max(0.0, twilio.silent_at - twilio.hung_up_at)
            outcome = f"hung up after {twilio.hung_up_at - began:.1f} s, cut off {cut_off_s:.1f} s"
        print(
            f"  voice made {label:<21}sent after {twilio.last_frame_at - began:.1f} s, {outcome}"
        )


if __name__ == "__main__":
    asyncio.run(main())
