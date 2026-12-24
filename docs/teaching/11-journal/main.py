"""Chapter 11 — open the first recording. Delegates to investigate.py.

    uv run python docs/teaching/11-journal/main.py

The other scripts:

  real_turn.py              one turn through a real EasyCat session, read back
  investigate.py            print and filter the records of any bundle
  session_context_probe.py  what a search for one turn leaves out
  generate_bundles.py       rebuild the three recordings in bundles/

Any arguments (a bundle path and filters) are passed on to investigate.py.
"""

import runpy
import sys
from pathlib import Path

if __name__ == "__main__":
    here = Path(__file__).parent
    # Without arguments, open the first recording.
    if len(sys.argv) == 1:
        sys.argv.append(str(here / "bundles" / "bug_01_empty_final.bundle"))
    runpy.run_path(str(here / "investigate.py"), run_name="__main__")
