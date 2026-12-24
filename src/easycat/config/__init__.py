"""How to describe a bot, and how a description becomes a session.

:class:`EasyConfig` and :class:`TextSessionConfig` name the parts, and
:func:`create_session` and :func:`create_text_session` build them. The telephony
settings come from :mod:`easycat.telephony.config`.
"""

from __future__ import annotations

from easycat.config.easy import (
    EasyConfig,
    TextSessionConfig,
    TransportConfig,
    create_session,
    create_text_session,
)
from easycat.errors import EasyConfigError
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig, VoicemailDetectionConfig

__all__ = [
    "EasyConfig",
    "EasyConfigError",
    "OutboundCallConfig",
    "TelephonyConfig",
    "TextSessionConfig",
    "TransportConfig",
    "VoicemailDetectionConfig",
    "create_session",
    "create_text_session",
]
