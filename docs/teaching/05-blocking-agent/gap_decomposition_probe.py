"""Where does the silence go, and what makes it longer?

Runs the chapter's real ``run_turn`` for a short, a medium and a long reply. The
services are scripted and the clock is simulated, so the sums are exact: end silence
500 ms, STT 150 ms, an LLM that starts after 400 ms and then writes 50 tokens a second,
and a TTS whose first sound takes 250 ms.

    uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py
    uv run python docs/teaching/05-blocking-agent/gap_decomposition_probe.py --draw

``--draw`` prints one turn the way ``main.py`` does, with a reply of 25 tokens or the number
you give it, for example ``--draw 150``.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
import types
from contextlib import redirect_stdout
from types import SimpleNamespace

# ``main`` imports the OpenAI SDK, which this probe never calls. Stand in for it during
# the import only, so the probe also runs where the SDK is not installed.
_had_openai = "openai" in sys.modules
if not _had_openai:
    sys.modules["openai"] = types.SimpleNamespace(AsyncOpenAI=object)
try:
    import main as chapter
finally:
    if not _had_openai:
        sys.modules.pop("openai", None)

STT_MS = 150
FIRST_TOKEN_MS = 400
TOKENS_PER_S = 50
TTS_FIRST_SOUND_MS = 250
TTS_WHOLE_REPLY_MS = 800
REPLY_TOKENS = (5, 25, 150)


class ProbeJournal:
    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def append(self, **row: object) -> None:
        self.rows.append(row)


class ScriptedSTT:
    async def events(self):
        yield SimpleNamespace(type=chapter.STTEventType.FINAL, text="How do rainbows form?")


class AcceptingTransport:
    async def send_audio(self, _chunk: object) -> bool:
        return True


async def time_one_turn(reply_tokens: int) -> dict[str, object]:
    """Run one real turn on a clock that only the scripted services move."""
    clock = {"ms": 0.0}
    journal = ProbeJournal()

    async def scripted_agent(_client: object, _text: str) -> str:
        clock["ms"] += FIRST_TOKEN_MS + 1000 * reply_tokens / TOKENS_PER_S
        return f"<a reply of {reply_tokens} tokens>"

    async def scripted_speak(transport, _text: str, *, tts=None) -> tuple[int, int]:
        clock["ms"] += TTS_FIRST_SOUND_MS
        await transport.send_audio(object())
        clock["ms"] += TTS_WHOLE_REPLY_MS - TTS_FIRST_SOUND_MS
        return 1, 0

    real = chapter.time, chapter.blocking_agent, chapter.speak
    chapter.time = SimpleNamespace(monotonic=lambda: clock["ms"] / 1000)
    chapter.blocking_agent, chapter.speak = scripted_agent, scripted_speak
    try:
        clock["ms"] = chapter.END_SILENCE_MS + STT_MS  # the user's last sound was at 0
        await chapter.run_turn(
            AcceptingTransport(), ScriptedSTT(), None, None, journal, estimated_speech_end_t=0.0
        )
    finally:
        chapter.time, chapter.blocking_agent, chapter.speak = real

    gap = next(row["data"] for row in journal.rows if row["name"] == "turn.gap")
    return {
        "reply_tokens": reply_tokens,
        "end_silence_and_stt_ms": round(gap["estimated_speech_end_to_stt_final_ms"]),
        "llm_ms": round(gap["agent_ms"]),
        "tts_first_sound_ms": round(gap["tts_ms"]),
        "voice_to_voice_ms": round(gap["estimated_speech_end_to_first_audio_ms"]),
    }


async def probe() -> list[dict[str, object]]:
    return [await time_one_turn(tokens) for tokens in REPLY_TOKENS]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Where does the silence go?")
    parser.add_argument(
        "--draw",
        type=int,
        nargs="?",
        const=25,
        metavar="TOKENS",
        help="draw one turn as main.py does, with a reply this long (default: 25)",
    )
    draw_tokens = parser.parse_args().draw
    if draw_tokens is not None:
        asyncio.run(time_one_turn(draw_tokens))
    else:
        with redirect_stdout(io.StringIO()):
            rows = asyncio.run(probe())
        print("[\n  " + ",\n  ".join(json.dumps(row) for row in rows) + "\n]")
