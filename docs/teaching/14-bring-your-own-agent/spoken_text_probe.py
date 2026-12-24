"""Chapter 14 — compare what a model writes with what the TTS is given.

It runs the output processors from this chapter's ``main.py`` on a few sentences.
There is no session, no API key, and no sound.

    uv run python docs/teaching/14-bring-your-own-agent/spoken_text_probe.py
"""

from __future__ import annotations

import json

import main as chapter

from easycat.llm_output_processing import apply_output_processors
from easycat.tts.input import TTSInput

SENTENCES = (
    "Welcome to **EasyCat**.",
    "Call me at 555-867-5309.",
    "See [our site](https://example.com/hours) for `opening_hours`.",
    "The total is $12.50.",
)


def probe() -> list[dict[str, str]]:
    processors = chapter.build_output_processors()
    return [
        {
            "model_wrote": sentence,
            "tts_receives": apply_output_processors(
                TTSInput(sentence), processors, is_final=True, is_streaming=False
            ).text,
        }
        for sentence in SENTENCES
    ]


if __name__ == "__main__":
    print(json.dumps(probe(), indent=2))
