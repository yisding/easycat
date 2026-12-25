"""Read a setting of the bot from the environment, or stop with a clear message."""

from __future__ import annotations

import os

from easycat._internal.credentials import has_usable_credential


def require_env(name: str) -> str:
    """Load a required environment variable or exit with a clear message.

    The raised ``SystemExit`` carries the same ``EASYCAT_Exxx`` ``easycat
    doctor`` reports for this cause — ``EASYCAT_E203`` for a known provider
    credential, ``EASYCAT_E210`` for any other project variable —
    under ``easycat_code`` / ``easycat_context`` and as an exception note.
    An unset, empty, or whitespace-only value counts as missing.
    """
    value = os.getenv(name)
    # Blank and whitespace-only values are missing, as in ``easycat doctor``
    # and ``VoiceApp``; a usable value is returned unchanged.
    if not has_usable_credential(value):
        err = SystemExit(
            f"{name} is required. Set it before running, for example: "
            f"export {name}=...; verify provider keys with `uv run easycat doctor`. "
            "With a project `.env`, run commands as `uv run --env-file .env ...` "
            "and verify with `uv run easycat doctor --env-file .env`."
        )
        # The code gets an attribute of its own, because ``SystemExit.code`` is the message that
        # the interpreter prints. The imports are here to keep a good start fast.
        from easycat._provider_registry import credential_env_vars
        from easycat.errors import EASYCAT_E203, EASYCAT_E210

        coded = (
            EASYCAT_E203(var=name)
            if name in set(credential_env_vars().values())
            else EASYCAT_E210(var=name)
        )
        err.easycat_code = coded.code  # type: ignore[attr-defined]
        err.easycat_context = coded.context  # type: ignore[attr-defined]
        err.add_note(f"{coded.code}: {coded.message}")
        raise err
    return value
