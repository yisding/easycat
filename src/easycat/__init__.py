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

import logging
from typing import TYPE_CHECKING

from easycat._internal.lazy_exports import lazy_exports

if TYPE_CHECKING:
    from easycat._internal.version import __version__ as __version__
    from easycat._launch.require_env import require_env as require_env
    from easycat.app import VoiceApp as VoiceApp
    from easycat.audio.format import AudioChunk as AudioChunk
    from easycat.audio.format import AudioFormat as AudioFormat
    from easycat.bundles.bundle import RunBundle as RunBundle
    from easycat.errors import EasyCatError as EasyCatError
    from easycat.server.session_manager import SessionManager as SessionManager
    from easycat.session._session import Session as Session
    from easycat.session.actions import SessionActions as SessionActions
    from easycat.session.debug import DebugConfig as DebugConfig
    from easycat.session.turn_manager import TurnMode as TurnMode
    from easycat.session.turn_manager import TurnTakingConfig as TurnTakingConfig
    from easycat.smart_turn import SmartTurnConfig as SmartTurnConfig
    from easycat.telephony.config import TelephonyConfig as TelephonyConfig
    from easycat.timeouts import TimeoutConfig as TimeoutConfig
    from easycat.vad.factory import VADConfig as VADConfig
else:
    __getattr__, __dir__, __all__ = lazy_exports(
        __name__,
        {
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
            "__version__": "easycat._internal.version",
        },
    )

# A library stays silent until the program that uses it sets up logging.
logging.getLogger("easycat").addHandler(logging.NullHandler())
