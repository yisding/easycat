"""Chapter 4 — Add agent tools, session actions, events, and speech rules.

Dependencies:
    uv sync --extra quickstart --group dev
    OPENAI_API_KEY (run mode only)

Preflight:
    uv run easycat doctor
    uv run easycat doctor --json
    uv run easycat doctor --env-file .env
    uv run easycat doctor --env-file .env --json

Run:
    uv run python docs/using-easycat/04-tools-actions/main.py preview
    uv run python docs/using-easycat/04-tools-actions/main.py run
    uv run python docs/using-easycat/04-tools-actions/main.py run --tool-delay 3
    If the key lives in .env, add `--env-file .env` after `uv run`.
"""

import argparse
import asyncio
from collections.abc import Sequence

from easycat import Session, SessionActions, VoiceApp, require_env
from easycat.agents import OpenAIAgentsBridge
from easycat.config import EasyConfig
from easycat.events import ToolCallResult, ToolCallStarted
from easycat.helpers import run_session
from easycat.text import PauseProcessor, default_pronunciation_processors
from easycat.text.processors import LLMOutputProcessor
from easycat.tts.input import TTSInput

CONTACT_RESULT = "Siobhan Nguyen's phone number is +1 (555) 123-4567."


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Preview speech rules offline or run the tool-enabled voice app."
    )
    parser.add_argument("mode", choices=("preview", "run"))
    parser.add_argument(
        "--tool-delay",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="Make the contact lookup this slow, to hear what a caller hears.",
    )
    return parser.parse_args()


def build_output_processors() -> list[LLMOutputProcessor]:
    """Respell two names, and slow down anything shaped like a phone number."""
    return default_pronunciation_processors(
        name_pronunciations={"Siobhan": "shi-vawn", "Nguyen": "win"}
    )


# A tempting home-made rule: "a digit, then digits and separators". Dates fit too.
CARELESS_PROCESSORS = [
    PauseProcessor(
        pattern=r"\+?\d[\d\s().-]{5,}\d",
        unit_pattern=r"\d",
        minimum_units=7,
        style="ellipsis",
    )
]


def spoken_text(text: str, processors: Sequence[LLMOutputProcessor]) -> str:
    payload = TTSInput(text=text)
    for processor in processors:
        payload = processor.process(payload, is_final=True, is_streaming=False)
    return payload.text


def preview() -> None:
    text = f"{CONTACT_RESULT} Updated 2026-12-24."
    print("Agent text:", text)
    print("Spoken text:", spoken_text(text, build_output_processors()))
    print("Careless rule:", spoken_text("Updated 2026-12-24.", CARELESS_PROCESSORS))


def build_live_session(tool_delay: float = 0.0) -> Session:
    try:
        from agents import Agent, RunContextWrapper, function_tool  # type: ignore[import-untyped]
    except ImportError as exc:
        raise SystemExit(
            "This chapter needs the quickstart dependencies. Run "
            "`uv sync --extra quickstart --group dev`."
        ) from exc

    require_env("OPENAI_API_KEY")
    actions = SessionActions()

    @function_tool
    async def lookup_contact(name: str) -> str:
        """Look up one fictional contact by name."""
        await asyncio.sleep(tool_delay)
        if name.casefold() == "siobhan nguyen":
            return CONTACT_RESULT
        return f"No contact named {name} was found."

    @function_tool
    def finish_conversation(
        ctx: RunContextWrapper[SessionActions],
        reason: str = "",
    ) -> str:
        """End the voice session gracefully after the user says goodbye."""
        ctx.context.end_call(reason=reason or "user said goodbye")
        return "I'll end our conversation after this response."

    bridge = OpenAIAgentsBridge(
        agent=Agent(
            name="contact-guide",
            instructions=(
                "You are a concise voice assistant for a fictional contact directory. "
                "Use lookup_contact for contact questions. Open the answer with the short "
                "sentence 'I found that contact.' When the user says goodbye, "
                "use finish_conversation. Do not invent contacts or phone numbers."
            ),
            tools=[lookup_contact, finish_conversation],
        ),
        context=actions,
    )
    config = EasyConfig.mic(
        agent=bridge,
        session_actions=actions,
        output_processors=build_output_processors(),
    )
    session = VoiceApp(config=config).session("local")
    session.on(ToolCallStarted, lambda e: print(f"[tool started] {e.tool_name} ({e.call_id})"))
    session.on(ToolCallResult, lambda e: print(f"[tool result] {e.call_id}: {e.result}"))
    return session


def main() -> None:
    args = parse_args()
    if args.mode == "preview":
        preview()
        return
    run_session(build_live_session(args.tool_delay))


if __name__ == "__main__":
    main()
