"""EasyCat: give an AI agent ears and a voice.

::

    from agents import Agent
    from easycat import VoiceApp

    agent = Agent(name="Assistant", instructions="Answer in one or two short sentences.")
    VoiceApp(agent).run()

That talks to you through your microphone. ``run("text")`` is a chat in the terminal,
``run("browser")`` a web page and ``run("twilio")`` a phone number.

Install ``easycat[quickstart]``, set ``OPENAI_API_KEY``, and check your machine with
``easycat doctor``.

This package exports the app, the session, and the settings that a :class:`VoiceApp`
takes. Everything else is in the module that owns it, such as ``easycat.events``,
``easycat.agents`` or ``easycat.testing``.
"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    __version__: str

    from easycat._launch.require_env import require_env
    from easycat.app import VoiceApp
    from easycat.audio.format import AudioChunk, AudioFormat
    from easycat.bundles.bundle import RunBundle
    from easycat.errors import EasyCatError
    from easycat.server.session_manager import SessionManager
    from easycat.session._session import Session
    from easycat.session.actions import SessionActions
    from easycat.session.debug import DebugConfig
    from easycat.session.turn_manager import TurnMode, TurnTakingConfig
    from easycat.smart_turn import SmartTurnConfig
    from easycat.telephony.config import TelephonyConfig
    from easycat.timeouts import TimeoutConfig
    from easycat.vad.factory import VADConfig

# Each name loads its module when it is first used, so that ``import easycat`` is fast.
_EXPORTS = {
    "VoiceApp": "easycat.app",
    "Session": "easycat.session._session",
    "SessionManager": "easycat.server.session_manager",
    "SessionActions": "easycat.session.actions",
    "TurnTakingConfig": "easycat.session.turn_manager",
    "TurnMode": "easycat.session.turn_manager",
    "VADConfig": "easycat.vad.factory",
    "SmartTurnConfig": "easycat.smart_turn",
    "TimeoutConfig": "easycat.timeouts",
    "TelephonyConfig": "easycat.telephony.config",
    "DebugConfig": "easycat.session.debug",
    "AudioChunk": "easycat.audio.format",
    "AudioFormat": "easycat.audio.format",
    "RunBundle": "easycat.bundles.bundle",
    "EasyCatError": "easycat.errors",
    "require_env": "easycat._launch.require_env",
}

__all__ = [*_EXPORTS]  # noqa: PLE0604 the names come from the table

# A library stays silent until the program that uses it sets up logging.
logging.getLogger("easycat").addHandler(logging.NullHandler())


def __getattr__(name: str) -> Any:
    if name == "__version__":
        value = _version()
    elif name in _EXPORTS:
        value = getattr(importlib.import_module(_EXPORTS[name]), name)
    else:
        raise AttributeError(f"module 'easycat' has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, "__version__"})


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("easycat")
    except PackageNotFoundError:  # A source checkout that was never installed.
        return "0+unknown"
