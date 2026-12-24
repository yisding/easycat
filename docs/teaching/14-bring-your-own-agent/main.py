"""Chapter 14 — bring your own agent.

Chapter 13 handed EasyCat an agent built with the OpenAI Agents SDK. This script uses
the same audio pipeline with a plain Python class as the agent. The class:

1. streams its reply, so the first sentence can be spoken while the rest is written;
2. stops writing when the caller interrupts, and corrects its own history afterwards;
3. hangs up when the caller says goodbye, after the farewell has been spoken.

Three output processors also adjust each piece of text just before the TTS reads it.

    uv run python docs/teaching/14-bring-your-own-agent/main.py

Dependencies:
    uv sync --extra quickstart --group dev
    export OPENAI_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

from easycat import (
    EasyConfig,
    LocalTransportConfig,
    MarkdownStripProcessor,
    attach_runtime_feedback,
    create_session,
    default_pronunciation_processors,
    export_debug_bundle,
    wait_for_shutdown_signal,
)
from easycat.cancel import CancelToken
from easycat.integrations.agents.base import AgentRecorder, CancellationMode
from easycat.llm_output_processing import LLMOutputProcessor
from easycat.session.actions import EndCallAction, SessionActions

if TYPE_CHECKING:
    from openai import AsyncOpenAI

MODEL = "gpt-5.6-luna"
RUNS_DIR = Path(__file__).parent / "runs"


def _display_path(path: Path) -> Path:
    try:
        return path.relative_to(Path.cwd())
    except ValueError:
        return path


def measurement_commands(path: Path) -> tuple[str, str]:
    """The two `easycat latency` commands that read this recording."""
    base = ["uv", "run", "easycat", "latency", str(_display_path(path))]
    return (
        shlex.join(base),
        shlex.join([*base, "--json"]),
    )


def pronunciation_command(path: Path) -> str:
    """List the exact text that was handed to the TTS."""
    return shlex.join(
        [
            "uv",
            "run",
            "easycat",
            "journal",
            "grep",
            str(_display_path(path)),
            "--query",
            "tts_payload_prepared",
            "--json",
        ]
    )


def build_output_processors() -> list[LLMOutputProcessor]:
    """Turn text written for a screen into text written for a voice."""
    return [
        MarkdownStripProcessor(),
        *default_pronunciation_processors(
            name_pronunciations={"easycat": "ee zee cat"},
            phone_ellipsis_count=1,
        ),
    ]


class MyWorkflow:
    """An agent with no framework: a message list and the OpenAI chat API."""

    def __init__(self, client: AsyncOpenAI, actions: SessionActions) -> None:
        self._client = client
        self._actions = actions
        self._history: list[dict] = [
            {
                "role": "system",
                "content": (
                    "You are a helpful voice assistant. Your words are read aloud, so write "
                    "plain sentences without lists or links. Keep replies under two sentences."
                ),
            }
        ]

    async def on_user_turn(
        self,
        text: str,
        *,
        recorder: AgentRecorder,  # naming this parameter selects deep mode
        cancel_token: CancelToken | None,
    ) -> AsyncIterator[str]:
        self._history.append({"role": "user", "content": text})

        # A keyword check keeps the example short. A real agent would use a tool call.
        if any(w in text.lower() for w in ("bye", "hang up", "goodbye")):
            # This only queues the request. EasyCat hangs up after the farewell has been
            # spoken. no_interrupt=True: talking over the farewell does not cancel it.
            self._actions.enqueue(
                EndCallAction(reason="user requested hang-up", no_interrupt=True)
            )
            reply = "Sure, ending the call. Goodbye."
            self._history.append({"role": "assistant", "content": reply})
            yield reply
            return

        stream = await self._client.chat.completions.create(
            model=MODEL,
            reasoning_effort="none",
            messages=self._history,
            stream=True,
        )
        full = ""
        try:
            async with stream as response_stream:
                async for chunk in response_stream:
                    if cancel_token is not None and cancel_token.is_cancelled:
                        break
                    delta = chunk.choices[0].delta.content or ""
                    if not delta:
                        continue
                    full += delta
                    yield delta
        finally:
            # This also runs when EasyCat closes the generator after a barge-in. Store what
            # was written; apply_interruption then cuts it back to what was heard.
            if full:
                self._history.append({"role": "assistant", "content": full})

    def apply_interruption(self, delivered_text: str, mode: CancellationMode) -> None:
        """EasyCat calls this after a barge-in with the text the caller heard."""
        suffix = "..." if delivered_text and mode is CancellationMode.IMMEDIATE_STOP else ""
        self.replace_last_assistant_text(f"{delivered_text}{suffix}")

    def replace_last_assistant_text(self, text: str) -> None:
        """Change the last reply, unless the caller has spoken since."""
        for message in reversed(self._history):
            if message["role"] == "assistant":
                message["content"] = text
                return
            if message["role"] == "user":
                # Nothing was written for this turn. Leave the previous reply alone.
                return

    def snapshot_state(self) -> dict[str, object]:
        """Choose what a debug bundle may contain about this agent: counts, no words."""
        last_assistant = next(
            (
                str(message["content"])
                for message in reversed(self._history)
                if message["role"] == "assistant"
            ),
            "",
        )
        return {
            "message_count": len(self._history),
            "history_roles": [str(message["role"]) for message in self._history],
            "last_assistant_chars": len(last_assistant),
            "session_action_pending": self._actions.has_pending,
        }


async def main() -> None:
    from openai import AsyncOpenAI

    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY.")

    # This script created the client, so this script closes it, after the session.
    async with AsyncOpenAI() as client:
        actions = SessionActions()  # the workflow adds requests, the session runs them
        workflow = MyWorkflow(client, actions)

        config = EasyConfig(
            agent=workflow,  # EasyCat finds on_user_turn and wraps it in a bridge
            transport=LocalTransportConfig(),
            stt="openai-realtime",
            tts="openai",
            on_agent_failure="Sorry, I lost my train of thought. Could you say that again?",
            output_processors=build_output_processors(),
            session_actions=actions,
            debug="light",
        )
        session = create_session(config)
        attach_runtime_feedback(session)

        try:
            async with session:
                print("Talk to your custom agent. Say 'goodbye' to have it hang up.\n")
                await wait_for_shutdown_signal(session)
        finally:
            # The session has stopped by now, but its journal can still be read.
            RUNS_DIR.mkdir(exist_ok=True)
            path = RUNS_DIR / f"ch14-bridge-{int(time.time())}.bundle"
            try:
                export_debug_bundle(session, path, overwrite=True)
                print(f"Wrote bundle → {_display_path(path)}")
                human_command, json_command = measurement_commands(path)
                print("Measure it with:")
                print(f"  {human_command}")
                print(f"  {json_command}")
                print("See the exact text the TTS was given with:")
                print(f"  {pronunciation_command(path)}")
            except Exception as exc:  # noqa: BLE001 — teaching script
                print(f"(no bundle written: {exc})")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
