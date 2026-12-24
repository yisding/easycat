"""Chapter 7 — the same bot with nothing covering the wait. Run this one first.

This runs ``main.py --no-filler``. Ask for the weather and listen to how long the line
stays dead, then run ``main.py`` and ask again.

    uv run python docs/teaching/07-tools/blocking_tool.py

Dependencies:
    uv sync --extra quickstart --extra deepgram --group dev
    export OPENAI_API_KEY=...
    export DEEPGRAM_API_KEY=...
    uv run easycat doctor
    uv run easycat doctor --env-file .env         # if keys live in .env
    uv run easycat doctor --env-file .env --json  # for parseable checks
    Add `--env-file .env` after `uv run` on script commands if keys live in `.env`.
"""

import runpy
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.argv.append("--no-filler")
    runpy.run_path(str(Path(__file__).parent / "main.py"), run_name="__main__")
