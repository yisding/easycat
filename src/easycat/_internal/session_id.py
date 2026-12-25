"""The one rule for a session id, which also names folders and files."""

from __future__ import annotations

import re

_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def validate_session_id(session_id: str) -> str:
    """Return *session_id* if it is safe as a file name, or raise ``ValueError``."""
    if not isinstance(session_id, str) or _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise ValueError(
            "session_id must be 1-128 ASCII letters, digits, '.', '_', or '-', "
            f"starting with a letter or digit: {session_id!r}"
        )
    return session_id
