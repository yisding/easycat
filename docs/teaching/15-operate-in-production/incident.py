"""Chapter 15 — record a small production incident to investigate.

Two customers phone a shop at the same time. Each asks three questions. One of the
answers is slow for a reason the slow customer has nothing to do with. The script writes
one debug bundle per call, the same kind of file a real server gives you.

    uv run python docs/teaching/15-operate-in-production/incident.py

Then follow the chapter's incident section. The sessions, journals, and bundles are real
EasyCat; the callers, STT, and TTS are fakes. You need no API key, microphone, or speaker.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
from pathlib import Path

from easycat import Session, SessionManager
from easycat.bundles import export_debug_bundle
from easycat.config import EasyConfig, create_session
from easycat.events import STTEvent, STTEventType, VADStartSpeaking, VADStopSpeaking
from easycat.testing.scripted import ScriptedSTT, ScriptedTransport, ScriptedTTS, ScriptedVAD

RUNS_DIR = Path(__file__).parent / "runs"

# Each question is (first frame of speech, last frame of speech, words). A frame is 20 ms.
CALLER_A = (
    (10, 40, "Are you open today?"),
    (110, 135, "What time do you close?"),
    (240, 265, "Do you sell gift cards?"),
)
CALLER_B = (
    (20, 50, "Can I ask about a delivery?"),
    (105, 130, "Where is my order?"),
    (250, 275, "Thank you, is that all?"),
)
CALL_LENGTH_S = 8.5


class ShopAgent:
    """Answer in about a quarter of a second, unless the caller asks about an order."""

    async def on_user_turn(self, text: str, *, recorder, cancel_token):
        await asyncio.sleep(0.25)
        if "order" in text:
            recorder.record_tool_call("start", "look_up_order", call_id="lookup-1")
            time.sleep(1.4)  # noqa: ASYNC251 - the bug this incident is about
            recorder.record_tool_call("result", "look_up_order", call_id="lookup-1")
        yield "Yes, let me tell you about that."


class PhoneLine(ScriptedTransport):
    async def receive_audio(self):
        for chunk in self._chunks:
            await asyncio.sleep(0.02)
            yield chunk


class ScriptedCaller(ScriptedVAD):
    """Start and stop speaking at the frames given in the script."""

    def __init__(self, questions) -> None:
        super().__init__()
        self._starts = {start for start, _stop, _text in questions}
        self._stops = {stop for _start, stop, _text in questions}

    async def process(self, chunk):
        self._seen += 1
        if self._seen in self._starts:
            yield VADStartSpeaking()
        if self._seen in self._stops:
            yield VADStopSpeaking()


class ScriptedRecogniser(ScriptedSTT):
    """Return the next question 60 ms after EasyCat asks for the final text."""

    def __init__(self, questions) -> None:
        super().__init__()
        self._texts = iter([text for _start, _stop, text in questions])
        self._finalising: asyncio.Task[None] | None = None

    async def commit_segment(self) -> bool:
        self._finalising = asyncio.create_task(self._finalise(next(self._texts)))
        return True

    async def _finalise(self, text: str) -> None:
        await asyncio.sleep(0.06)
        await self._events.put(STTEvent(type=STTEventType.FINAL, text=text))

    async def end_stream(self) -> None:
        if self._finalising is not None:
            await self._finalising
            self._finalising = None
        await self._events.put(None)


class ShopVoice(ScriptedTTS):
    async def synthesize(self, payload):
        await asyncio.sleep(0.1)
        async for event in super().synthesize(payload):
            yield event


def answer_call(name: str, questions):
    return create_session(
        EasyConfig(
            agent=ShopAgent(),
            transport=PhoneLine(450),
            vad=ScriptedCaller(questions),
            stt=ScriptedRecogniser(questions),
            tts=ShopVoice(10),
            smart_turn=False,
            session_id=name,
        )
    )


async def take_calls() -> dict[str, Session]:
    calls = {
        "caller-a": answer_call("caller-a", CALLER_A),
        "caller-b": answer_call("caller-b", CALLER_B),
    }
    manager: SessionManager[str] = SessionManager()
    async with (
        manager.connection("caller-a", calls["caller-a"]),
        manager.connection("caller-b", calls["caller-b"]),
    ):
        await asyncio.sleep(CALL_LENGTH_S)
    return calls


def record(out_dir: Path) -> list[Path]:
    """Run both calls, then save one bundle for each. The journals outlive the sessions."""
    calls = asyncio.run(take_calls())
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for name, session in calls.items():
        paths.append(out_dir / f"{name}.bundle")
        export_debug_bundle(session, paths[-1], overwrite=True)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="incident", help="folder below runs/ for the bundles")
    args = parser.parse_args()

    print(f"Two calls are running for about {CALL_LENGTH_S:.0f} seconds...")
    paths = record(RUNS_DIR / args.name)
    print("Caller A reports that the bot went quiet in the middle of the call. The bundles:")
    for path in paths:
        print(f"  {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")


if __name__ == "__main__":
    os.environ.setdefault("EASYCAT_LOG_LEVEL", "error")
    main()
