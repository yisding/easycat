"""Top-level configuration and session factories for EasyCat.

The "super easy" surface lives in :mod:`easycat.config.easy` (the
:class:`EasyConfig` / :class:`TextSessionConfig` dataclasses),
:mod:`easycat.telephony.config` (the telephony settings nested in
them), and :mod:`easycat.config._factory` (the
:func:`create_session` / :func:`create_text_session` factories). This package
``__init__`` is a thin re-export hub so ``easycat.config.X`` keeps working —
it deliberately does NOT import :mod:`easycat.telephony.wiring` at
module scope so touching :class:`EasyConfig` never pulls in the outbound
telephony stack.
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
