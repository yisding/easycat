"""Chapter 9 entry point: runs the finished version, estimate.py.

    uv run python docs/teaching/09-interruption/main.py

The chapter builds up to it in three steps, each a script you can run on its own:

  ignore.py    9a  the bot hears you interrupt and carries on
  cancel.py    9b  the bot stops, but thinks it said everything
  estimate.py  9c  the bot stops and remembers what you heard
"""

import runpy
from pathlib import Path

if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).parent / "estimate.py"), run_name="__main__")
