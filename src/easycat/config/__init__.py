"""How to describe a bot, and how a description becomes a session.

:class:`EasyConfig` and :class:`TextSessionConfig` (in :mod:`easycat.config.easy`)
name the parts, and :func:`create_session` and :func:`create_text_session` build
them. The telephony settings come from :mod:`easycat.telephony.config`. Importing
this package does not load the outbound-calling code, which is imported when a
session needs it.
"""

from __future__ import annotations

from easycat.config._factory import (
    _create_transport,
    _emit_provider_versions,
    _safe_config_ns,
    _transport_factories,
    create_session,
    create_text_session,
)
from easycat.config.easy import (
    EasyConfig,
    EasyConfigError,
    TextSessionConfig,
    TransportConfig,
    _AgentSessionConfig,
)
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig, VoicemailDetectionConfig

# Public surface — what an app imports from ``easycat.config`` (and what the
# package root re-exports). The private symbols above stay importable for
# internal call sites and tests but are intentionally kept off ``__all__``.
__all__ = [
    "EasyConfig",
    "EasyConfigError",
    "OutboundCallConfig",
    "TelephonyConfig",
    "TextSessionConfig",
    "VoicemailDetectionConfig",
    "create_session",
    "create_text_session",
]


def _create_telephony_helpers(*args: object, **kwargs: object):
    """Thin re-export of the telephony helper builder.

    Kept here (rather than imported at module scope) so importing
    ``easycat.config`` never loads the outbound telephony stack. Internal
    callers and tests reach it via ``easycat.config._create_telephony_helpers``;
    it returns the typed :class:`~easycat.telephony.wiring.TelephonyHelpers`.
    """
    from easycat.telephony.wiring import create_telephony_helpers

    return create_telephony_helpers(*args, **kwargs)  # type: ignore[arg-type]
