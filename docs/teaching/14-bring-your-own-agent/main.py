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
    export OPENAI_API_KEY=...    # or add `--env-file .env` after `uv run`
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

from easycat import SessionActions, VoiceApp
from easycat.agents.base import AgentRecorder
from easycat.cancel import CancelToken
from easycat.session.actions import EndCallAction
from easycat.text import (
    LLMOutputProcessor,
    MarkdownStripProcessor,
    default_pronunciation_processors,
)

if TYPE_CHECKING:
    from openai import AsyncOpenAI

MODEL = "gpt-5.6-luna"
RUNS_DIR = Path(__file__).parent / "runs"


def measurement_command(recordings: Path) -> str | None:
    """The `easycat latency` command for the newest recording in a directory."""
    newest = max(recordings.glob("*.zip"), key=lambda path: path.stat().st_mtime, default=None)
    if newest is None:
        return None
    if newest.is_relative_to(Path.cwd()):
        newest = newest.relative_to(Path.cwd())
    return shlex.join(["uv", "run", "easycat", "latency", str(newest)])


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

    def apply_interruption(self, delivered_text: str) -> None:
        """EasyCat calls this after a barge-in with the text the caller heard."""
        suffix = "..." if delivered_text else ""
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


async def talk() -> None:
    from openai import AsyncOpenAI

    # This script created the client, so this script closes it, after the session.
    async with AsyncOpenAI() as client:
        actions = SessionActions()  # the workflow adds requests, the session runs them
        app = VoiceApp(
            MyWorkflow(client, actions),  # EasyCat finds on_user_turn and wraps it in a bridge
            session_actions=actions,
            output_processors=build_output_processors(),
            on_agent_failure="Sorry, I lost my train of thought. Could you say that again?",
            record_to=RUNS_DIR,
        )
        print("Talk to your custom agent. Say 'goodbye' to have it hang up.\n")
        # app.run() does the same with an event loop of its own. This one is running already.
        await app.serve("local")


def main() -> None:
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY.")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(talk())
    if command := measurement_command(RUNS_DIR):
        print(f"Measure the last call with:\n  {command}")


if __name__ == "__main__":
    main()
