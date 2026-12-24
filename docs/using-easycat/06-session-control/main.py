"""Chapter 6: Control a Session directly.

    text   two typed turns, a reset, and a stop (no key, no audio)
    turn   one scripted voice turn, then three ways to end a call (no key, no audio)
    voice  a live session with your microphone

Dependencies:
    uv sync --extra quickstart --group dev
    OPENAI_API_KEY (voice mode only, for STT and TTS)

Preflight:
    uv run easycat doctor
    uv run easycat doctor --json
    uv run easycat doctor --env-file .env
    uv run easycat doctor --env-file .env --json

Run:
    uv run python docs/using-easycat/06-session-control/main.py text
    uv run python docs/using-easycat/06-session-control/main.py turn
    uv run python docs/using-easycat/06-session-control/main.py voice
    If the key lives in .env, add `--env-file .env` after `uv run`.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import time
from typing import Literal, cast

from easycat import (
    AgentDelta,
    AgentFinal,
    AgentRequestStarted,
    AudioChunk,
    AudioOut,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    EasyConfig,
    Session,
    SessionActions,
    STTFinal,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
    create_session,
    create_text_session,
    require_env,
)
from easycat.helpers import run_session
from easycat.stubs import (
    ScriptedTransport,
    ScriptedTTS,
    ScriptedVAD,
    scripted_turn_config,
    silent_pcm16_chunk,
)
from easycat.turn_manager import TurnManagerConfig

Mode = Literal["text", "turn", "voice"]

QUESTION_FRAMES = 40  # frames are 20 ms each: the scripted caller speaks for 0.8 s
REPLY_FRAMES = 50  # and the scripted voice answers for 1 s
FRAME_BYTES = 640  # 20 ms of 16 kHz, 16-bit mono audio
PATIENCE_S = 6 + REPLY_FRAMES * 0.02  # how long the demo waits before it gives up
TIMELINE = (
    VADStartSpeaking,
    TurnStarted,
    VADStopSpeaking,
    TurnEnded,
    STTFinal,
    AgentRequestStarted,
    AgentDelta,
    AgentFinal,
    BotStartedSpeaking,
    BotStoppedSpeaking,
    AudioOut,
)


class CounterWorkflow:
    """Deterministic state makes reset behavior visible without a model API."""

    def __init__(self) -> None:
        self.turns = 0

    async def on_user_turn(self, text: str) -> str:
        self.turns += 1
        return f"Workflow turn {self.turns}: {text}"

    def reset(self) -> None:
        self.turns = 0


class SupportDesk:
    """Answers every question with the opening hours, half a sentence at a time."""

    def __init__(self, actions: SessionActions, *, hang_up: bool = False) -> None:
        self.actions = actions
        self.hang_up = hang_up

    async def on_user_turn(self, text: str):
        await asyncio.sleep(0.15)  # a model needs a moment before its first word
        yield "We are open "
        await asyncio.sleep(0.05)
        yield "from nine to five."
        if self.hang_up:
            self.actions.end_call(reason="question answered")


class PhoneLine(ScriptedTransport):
    """A caller who asks one thing, then listens. It plays audio in real time."""

    async def receive_audio(self):
        while True:  # a line never stops sending; after the question it carries silence
            yield silent_pcm16_chunk(FRAME_BYTES)
            await asyncio.sleep(0.02)

    async def send_audio(self, chunk: AudioChunk) -> bool:
        await asyncio.sleep(chunk.duration_ms / 1000)
        return await super().send_audio(chunk)


def parse_mode() -> Mode:
    parser = argparse.ArgumentParser(
        description="Run an offline text or voice lifecycle, or a live voice Session."
    )
    parser.add_argument("mode", choices=("text", "turn", "voice"))
    return cast(Mode, parser.parse_args().mode)


async def run_text_demo() -> None:
    session = create_text_session(agent=CounterWorkflow(), debug="off")
    session.on(
        turn_started=lambda: print("[event] turn started"),
        agent_response=lambda text: print(f"[event] agent: {text}"),
        turn_ended=lambda: print("[event] turn ended"),
    )

    async with session:
        first = await session.send_text("first message")
        second = await session.send_text("second message")
        await session.reset_state()
        after_reset = await session.send_text("after reset")

    await session.wait_closed()
    print("Reply 1:", first)
    print("Reply 2:", second)
    print("Reply after reset:", after_reset)

    try:
        await session.send_text("too late")
    except RuntimeError as exc:
        print("Post-stop guard:", exc)


def build_scripted_call(*, hang_up: bool = False) -> tuple[Session, PhoneLine]:
    """Build a real Session whose providers are scripted stand-ins."""
    actions = SessionActions()
    line = PhoneLine()
    config = scripted_turn_config(
        agent=SupportDesk(actions, hang_up=hang_up), transcript="when are you open", debug="off"
    )
    config.transport = line
    config.vad = ScriptedVAD(start_chunk=1, stop_chunk=QUESTION_FRAMES)
    config.turn_taking = TurnManagerConfig()  # the normal wait: 500 ms of silence
    config.tts = ScriptedTTS(REPLY_FRAMES)
    config.session_actions = actions
    return create_session(config), line


async def print_one_turn() -> bool:
    """Print each event as it arrives. Return False if the reply never finishes."""
    session, _line = build_scripted_call()
    started = time.monotonic()
    frames_played = 0
    heard_it_all = asyncio.Event()

    def on_event(event: object) -> None:
        nonlocal frames_played
        if isinstance(event, AudioOut):
            frames_played += 1
            if frames_played not in (1, REPLY_FRAMES):
                return
        elapsed_ms = (time.monotonic() - started) * 1000
        text = getattr(event, "text", "")
        frame = f"frame {frames_played} of {REPLY_FRAMES}" if frames_played else ""
        print(f"{elapsed_ms:6.0f} ms  {type(event).__name__:<20}{text or frame}")
        if isinstance(event, BotStoppedSpeaking):
            heard_it_all.set()

    for event_type in TIMELINE:
        session.subscribe_event(event_type, on_event)
    async with session:
        try:
            await asyncio.wait_for(heard_it_all.wait(), timeout=PATIENCE_S)
        except TimeoutError:
            print(f"{'':9}  (gave up after {PATIENCE_S:.0f} seconds: the caller hears silence)")
            return False
    return True


async def end_while_speaking(label: str) -> None:
    """End one call 200 ms into a one-second reply, and count what was played."""
    session, line = build_scripted_call(hang_up=label == "end_call()")
    speaking = asyncio.Event()
    session.on(bot_started_speaking=speaking.set)
    await session.start()
    await asyncio.wait_for(speaking.wait(), timeout=PATIENCE_S)
    await asyncio.sleep(0.2)

    if label == "end_call()":
        with contextlib.suppress(TimeoutError):  # the agent asked for this one
            await asyncio.wait_for(session.wait_closed(), timeout=PATIENCE_S)
    await session.stop(force=label == "stop(force=True)")  # no effect if already closed
    print(f"{label:<18}played {len(line.sent):>2} of {REPLY_FRAMES} frames")


async def run_turn_demo() -> None:
    print("One voice turn")
    if not await print_one_turn():
        return
    print("\nEnd the call 200 ms into a one-second reply")
    for label in ("stop()", "stop(force=True)", "end_call()"):
        await end_while_speaking(label)


def run_voice_demo() -> None:
    require_env("OPENAI_API_KEY")
    session = create_session(EasyConfig.mic(agent=CounterWorkflow()))
    session.on(  # stop() removes these
        agent_response=lambda text: print(f"bot: {text}"),
        interruption=lambda: print("(you interrupted the bot)"),
        error=lambda exc, stage: print(f"{stage} failed: {exc}"),
    )
    transcripts = session.subscribe_event(  # this one stays until unsubscribed
        STTFinal, lambda event: print(f"you: {event.text}")
    )
    print("Speak now. Press Ctrl+C to finish.")
    try:
        run_session(session, feedback="off")  # we print the conversation ourselves
    finally:
        transcripts.unsubscribe()


def main() -> None:
    mode = parse_mode()
    if mode == "text":
        asyncio.run(run_text_demo())
        return
    if mode == "turn":
        asyncio.run(run_turn_demo())
        return
    run_voice_demo()


if __name__ == "__main__":
    main()
