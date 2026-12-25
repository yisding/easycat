"""Chapter 2 — Select STT/TTS providers and voices.

Dependencies:
    uv sync --extra quickstart --extra deepgram --extra elevenlabs --group dev
    OPENAI_API_KEY
    DEEPGRAM_API_KEY (deepgram-stt and elevenlabs-voice profiles)
    ELEVENLABS_API_KEY (elevenlabs-voice profile)

Preflight:
    uv run easycat doctor
    uv run easycat doctor --json
    uv run easycat doctor --env-file .env
    uv run easycat doctor --env-file .env --json
    uv run easycat doctor --provider deepgram
    uv run easycat doctor --provider elevenlabs

Run:
    uv run python docs/using-easycat/02-providers-and-voices/main.py list
    uv run python docs/using-easycat/02-providers-and-voices/main.py openai --voice alloy
    uv run python docs/using-easycat/02-providers-and-voices/main.py deepgram-stt --voice nova
    uv run python docs/using-easycat/02-providers-and-voices/main.py elevenlabs-voice
    Add --partials to watch the transcript form, or --record runs to save a bundle.
    If keys live in .env, add `--env-file .env` after `uv run`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Literal, cast

from easycat import VoiceApp, require_env
from easycat.config import EasyConfig
from easycat.events import STTPartial
from easycat.helpers import run_session
from easycat.stt import available_stt_providers
from easycat.tts import available_tts_providers
from easycat.tts.elevenlabs import ElevenLabsTTSConfig
from easycat.tts.openai import OpenAITTSConfig

Profile = Literal["list", "openai", "deepgram-stt", "elevenlabs-voice"]
PROFILES: tuple[Profile, ...] = ("list", "openai", "deepgram-stt", "elevenlabs-voice")


@dataclass(frozen=True)
class Options:
    profile: Profile
    voice: str | None
    partials: bool
    record: str | None


def parse_options() -> Options:
    parser = argparse.ArgumentParser(description="Compare EasyCat speech-provider specs.")
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument(
        "--voice",
        help="OpenAI voice name or ElevenLabs voice ID, depending on the profile.",
    )
    parser.add_argument(
        "--partials",
        action="store_true",
        help="Print the recognizer's running guesses while you are still talking.",
    )
    parser.add_argument(
        "--record",
        metavar="DIR",
        help="Save a bundle in DIR when the session stops, for `easycat latency`.",
    )
    args = parser.parse_args()
    return Options(
        profile=cast(Profile, args.profile),
        voice=args.voice,
        partials=args.partials,
        record=args.record,
    )


def list_providers() -> None:
    print("STT providers:", ", ".join(available_stt_providers()))
    print("TTS providers:", ", ".join(available_tts_providers()))


def build_app(options: Options) -> VoiceApp:
    try:
        from agents import Agent  # type: ignore[import-untyped]
    except ImportError as exc:
        raise SystemExit(
            "This chapter needs the quickstart dependencies. Run "
            "`uv sync --extra quickstart --extra deepgram --extra elevenlabs --group dev`."
        ) from exc

    def app(*, stt: str, tts: OpenAITTSConfig | ElevenLabsTTSConfig) -> VoiceApp:
        # The agent never changes, so anything you hear change is the speech layer.
        agent = Agent(
            name="feature-guide",
            instructions="Answer in one or two friendly sentences.",
        )
        return VoiceApp(
            config=EasyConfig.mic(agent=agent, stt=stt, tts=tts, record_to=options.record)
        )

    openai_tts = OpenAITTSConfig(
        api_key=require_env("OPENAI_API_KEY"),
        voice=options.voice or "alloy",
    )
    if options.profile == "openai":
        return app(stt="openai-realtime", tts=openai_tts)

    require_env("DEEPGRAM_API_KEY")
    if options.profile == "deepgram-stt":
        return app(stt="deepgram/nova-2", tts=openai_tts)

    if options.profile == "elevenlabs-voice":
        return app(
            stt="deepgram/nova-2",
            tts=ElevenLabsTTSConfig(
                api_key=require_env("ELEVENLABS_API_KEY"),
                model="eleven_flash_v2_5",
                voice=options.voice or "EXAVITQu4vr4xnSDxMaL",
            ),
        )

    raise ValueError("The list profile does not build a VoiceApp.")


def main() -> None:
    options = parse_options()
    if options.profile == "list":
        list_providers()
        return

    session = build_app(options).session("local")
    if options.partials:
        session.on(STTPartial, lambda event: print(f"   ... {event.text}"))
    run_session(session)


if __name__ == "__main__":
    main()
