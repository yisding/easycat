"""Chapter 14 — let the chapter's own workflow say goodbye and hang up.

This runs ``MyWorkflow`` from ``main.py`` on a real EasyCat ``Session``. The transcript
is the word "goodbye", which the workflow answers without calling a model. The fake TTS
makes one second of silence for each piece of text, and makes it at once. The output lists
what happened and when, read from the session's journal. You need no API key, microphone,
or speaker.

    uv run python docs/teaching/14-bring-your-own-agent/goodbye_probe.py
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import main as chapter

from easycat import create_session
from easycat.integrations.agents import GenericWorkflowBridge
from easycat.session.actions import SessionActions
from easycat.testing.scripted import ScriptedTransport, ScriptedTTS, scripted_turn_config

STEPS = (
    "stt_final",
    "agent_final",
    "tts_payload_prepared",
    "bot_started_speaking",
    "session_action_requested",
    "session_action_started",
    "session_action_completed",
    "session_action_failed",
    "bot_stopped_speaking",
)


class PhoneLine(ScriptedTransport):
    """Stay on the line after the caller's last word, and send silence."""

    async def receive_audio(self):
        async for chunk in super().receive_audio():
            yield chunk
        while True:
            await asyncio.sleep(0.02)
            yield chunk


async def probe() -> dict[str, object]:
    actions = SessionActions()
    no_client = SimpleNamespace()  # the goodbye branch never calls the model
    workflow = chapter.MyWorkflow(no_client, actions)
    config = scripted_turn_config(
        agent=GenericWorkflowBridge(workflow),
        transcript="goodbye",
    )
    config.transport = PhoneLine(3)
    config.tts = ScriptedTTS(50)  # 50 chunks of 20 ms for each piece of text
    config.session_actions = actions
    config.output_processors = chapter.build_output_processors()

    session = create_session(config)
    async with session:
        # Nobody calls stop() here. The action ends the session.
        await asyncio.wait_for(session.wait_ended(), timeout=20)

    steps = []
    records = [record for record in session.journal.read() if record.name in STEPS]
    for record in records:
        at_ms = (record.timing.mono_ns - records[0].timing.mono_ns) / 1e6
        detail = record.data.get("text") or record.data.get("prepared_text")
        name = f"{record.name}: {detail}" if detail else record.name
        steps.append(f"{at_ms:5.0f} ms  {name}")
    return {"steps": steps, "session_ended_itself": True}


if __name__ == "__main__":
    os.environ.setdefault("EASYCAT_LOG_LEVEL", "error")  # keep the output to one JSON document
    print(json.dumps(asyncio.run(probe()), indent=2))
