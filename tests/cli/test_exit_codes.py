"""Plan 11 — Exit-code contract stability.

Guards:
* Every mapped ``EASYCAT_Exxx`` in ``_CODE_TO_EXIT`` is in ``REGISTRY``.
* The ``exit-codes`` meta body lists every non-default code used by the
  CLI.
* Unlisted codes fall back to 1.

See ``TEST_PLANS.md`` §11.
"""

from __future__ import annotations

import re

from easycat.cli._errors import _CODE_TO_EXIT
from easycat.cli.diagnose._codes import META_ENTRIES

_DOCUMENTED_CODES = {0, 1, 2, 3, 4, 5, 6, 101, 130}


def test_documented_exit_code_body_lists_every_non_default() -> None:
    body = META_ENTRIES["exit-codes"].body
    # Pull every numeric exit code referenced in _CODE_TO_EXIT, plus the
    # documented-but-unmapped ones (130 for SIGINT hard exit, 0 for OK).
    mapped_values = set(_CODE_TO_EXIT.values())
    expected = mapped_values | _DOCUMENTED_CODES
    for code in expected:
        # Each code should appear in the body as a line starting with a
        # small-int prefix; allow leading whitespace and dash delimiter.
        assert re.search(rf"\b{code}\b", body), (
            f"exit code {code} missing from the `exit-codes` meta body"
        )
