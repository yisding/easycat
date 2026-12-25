"""Chapter 3 — Compare EasyCat conversation-control profiles.

Dependencies:
    uv sync --extra quickstart --group dev
    OPENAI_API_KEY (not needed for timeline)

Preflight:
    uv run easycat doctor
    uv run easycat doctor --json
    uv run easycat doctor --env-file .env
    uv run easycat doctor --env-file .env --json

Run:
    uv run python docs/using-easycat/03-conversation-controls/main.py timeline
    uv run python docs/using-easycat/03-conversation-controls/main.py balanced
    uv run python docs/using-easycat/03-conversation-controls/main.py vad-only
    uv run python docs/using-easycat/03-conversation-controls/main.py fast
    uv run python docs/using-easycat/03-conversation-controls/main.py clean
    uv run python docs/using-easycat/03-conversation-controls/main.py raw
    If the key lives in .env, add `--env-file .env` after `uv run`.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time
from dataclasses import replace
from typing import Any, Literal, cast

from easycat import TurnTakingConfig, VoiceApp, require_env
from easycat.config import EasyConfig
from easycat.events import EventBus, TurnEnded, VADStartSpeaking, VADStopSpeaking
from easycat.session.turn_manager import TurnManager
from easycat.smart_turn import SmartTurnResult
from easycat.testing.scripted import silent_pcm16_chunk

Profile = Literal["balanced", "vad-only", "fast", "clean", "raw"]
PROFILES: tuple[Profile, ...] = ("balanced", "vad-only", "fast", "clean", "raw")


def parse_command() -> Profile | Literal["timeline"]:
    parser = argparse.ArgumentParser(description="Compare conversation-control profiles.")
    parser.add_argument("profile", choices=("timeline", *PROFILES))
    return cast('Profile | Literal["timeline"]', parser.parse_args().profile)


def profile_config(profile: Profile) -> tuple[dict[str, Any], TurnTakingConfig]:
    if profile == "balanced":
        return {}, TurnTakingConfig()
    if profile == "vad-only":
        return (
            {"smart_turn": False, "enable_echo_cancellation": True},
            TurnTakingConfig(
                end_of_turn_silence_ms=700,
                punctuated_end_of_turn_silence_ms=250,
            ),
        )
    if profile == "fast":
        return (
            {
                "smart_turn": True,
                "smart_turn_sensitivity": 0.7,
                "enable_echo_cancellation": True,
            },
            # No punctuated_end_of_turn_silence_ms here: once smart turn has judged
            # a pause, punctuation in the transcript no longer shortens the wait.
            TurnTakingConfig(end_of_turn_silence_ms=400),
        )
    if profile == "clean":
        return (
            {
                "smart_turn": True,
                "smart_turn_sensitivity": 0.6,
                "enable_noise_reduction": True,
                "enable_echo_cancellation": True,
            },
            TurnTakingConfig(),
        )
    return (
        {
            "smart_turn": False,
            "enable_noise_reduction": False,
            "enable_echo_cancellation": False,
        },
        TurnTakingConfig(end_of_turn_silence_ms=700),
    )


def build_config(profile: Profile) -> EasyConfig:
    try:
        from agents import Agent  # type: ignore[import-untyped]
    except ImportError as exc:
        raise SystemExit(
            "This chapter needs the quickstart dependencies. Run "
            "`uv sync --extra quickstart --group dev`."
        ) from exc

    require_env("OPENAI_API_KEY")
    audio_options, turn_taking = profile_config(profile)
    return EasyConfig.mic(
        agent=Agent(
            name="feature-guide",
            instructions="Answer in one or two friendly sentences.",
        ),
        turn_taking=turn_taking,
        **audio_options,
    )


class FixedSmartTurn:
    """Stand-in for the smart-turn model: always the same score, after 30 ms."""

    def __init__(self, score: float) -> None:
        self.score = score

    async def detect(self, audio_chunks: list[Any]) -> SmartTurnResult:
        await asyncio.sleep(0.03)
        return SmartTurnResult(prediction=int(self.score > 0.5), probability=self.score)


async def time_one_pause(profile: Profile, score: float, final_text: str) -> int:
    """Return milliseconds from VAD's "speech stopped" to the end of the turn."""
    audio_options, turn_taking = profile_config(profile)
    config: Any = EasyConfig.mic(agent=None, **audio_options)
    if config.smart_turn.enabled:
        turn_taking = replace(
            turn_taking,
            endpoint_detector=FixedSmartTurn(score),
            endpoint_threshold=config.smart_turn.threshold,
        )

    turn_ended = asyncio.Event()
    bus = EventBus()
    bus.subscribe(TurnEnded, lambda _event: turn_ended.set())
    turns = TurnManager(bus, turn_taking)

    await turns.on_vad_event(VADStartSpeaking())
    turns.on_audio_frame(silent_pcm16_chunk())
    await turns.on_vad_event(VADStopSpeaking())
    stopped = time.monotonic()
    if final_text:
        pause = turns.capture_pause()
        await asyncio.sleep(0.1)  # the transcript arrives 100 ms into the pause
        turns.on_stt_final(final_text, pause=pause)
    await turn_ended.wait()
    elapsed_ms = (time.monotonic() - stopped) * 1000
    await turns.shutdown()
    return round(elapsed_ms / 10) * 10


async def print_timeline() -> None:
    """Put the same four pauses through every profile's real TurnManager."""
    # Building a config makes no network call, so a placeholder key is enough.
    os.environ.setdefault("OPENAI_API_KEY", "not-used-by-timeline")
    cases = {
        "finished (0.9)": (0.9, ""),
        "unsure (0.45)": (0.45, ""),
        "unfinished (0.1)": (0.1, ""),
        'ends in "." (0.1)': (0.1, "When are you open."),
    }
    print('Milliseconds from VAD\'s "speech stopped" to the end of the turn.')
    print("(0.9) and so on: how finished a stand-in smart-turn model says you sound.\n")
    print(f"{'profile':<9}" + "".join(f"{name:>19}" for name in cases))
    for profile in PROFILES:
        waits = await asyncio.gather(
            *(time_one_pause(profile, score, text) for score, text in cases.values())
        )
        print(f"{profile:<9}" + "".join(f"{wait:>19}" for wait in waits))


def main() -> None:
    command = parse_command()
    if command == "timeline":
        asyncio.run(print_timeline())
        return
    config = build_config(command)
    VoiceApp(config=config).run("local")


if __name__ == "__main__":
    main()
