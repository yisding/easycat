"""EasyCat — a voice bot in three lines.

Start here (requires ``uv add 'easycat[quickstart]'``)::

    from agents import Agent
    from easycat import EasyConfig, run
    run(EasyConfig.mic(agent=Agent(name="assistant", instructions="Be helpful.")))

Before the first run, set ``OPENAI_API_KEY`` and verify the environment with
``uv run easycat doctor``. If keys live in ``.env``, use
``uv run easycat doctor --env-file .env`` and
``uv run --env-file .env ...``.

``EasyConfig`` + ``run`` is the synchronous entry path; use ``await arun(...)``
when your application already owns an event loop. Drop to
``Session.from_providers(...)`` only when you need to hand-build provider instances.

The top-level package intentionally exposes the app-facing surface only;
providers, stage internals, and telephony/debug helpers stay importable
from their own modules. Exports load lazily via PEP 562 so cold starts stay
cheap.
"""

from __future__ import annotations

import importlib
import logging
from typing import TYPE_CHECKING

from easycat._public_api import LAZY_EXPORTS

# Library hygiene: stay silent unless the embedding application configures logging.
# https://docs.python.org/3/howto/logging.html#configuring-logging-for-a-library
logging.getLogger("easycat").addHandler(logging.NullHandler())

_LAZY_ATTR = LAZY_EXPORTS
_VERSION_ATTR = "__version__"


if TYPE_CHECKING:
    __version__: str

    from easycat._internal.logging import set_easycat_log_level
    from easycat.agents import auto_adapt_agent
    from easycat.app import VoiceApp
    from easycat.audio.format import (
        PCM16_MONO_8K,
        PCM16_MONO_16K,
        PCM16_MONO_24K,
        PCM16_MONO_48K,
        AudioChunk,
        AudioFormat,
    )
    from easycat.audio.noise_reduction import NoiseReducerConfig, create_noise_reducer
    from easycat.bundles.bundle import RunBundle
    from easycat.bundles.export import export_debug_bundle
    from easycat.cancel import CancelToken
    from easycat.config import (
        EasyConfig,
        OutboundCallConfig,
        TelephonyConfig,
        VoicemailDetectionConfig,
        create_session,
        create_text_session,
    )
    from easycat.errors import EasyCatError, EasyConfigError, ErrorEntry
    from easycat.events import (
        DTMF,
        AgentDelta,
        AgentFinal,
        AgentRequestStarted,
        AudioIn,
        AudioOut,
        BotStartedSpeaking,
        BotStoppedSpeaking,
        CallAnswered,
        CallEnded,
        CallFailed,
        CallInitiated,
        CallRinging,
        CallScreening,
        CallStateChanged,
        DTMFAggregated,
        Error,
        ErrorStage,
        Event,
        EventBus,
        Interruption,
        IVRAction,
        PlaybackMarkAck,
        ReconnectAttempt,
        ReconnectFailure,
        ReconnectSuccess,
        ScreeningResponse,
        ScreeningTimedOut,
        SessionActionCompleted,
        SessionActionFailed,
        SessionActionRequested,
        SessionActionStarted,
        STTFinal,
        STTPartial,
        SupervisorListenerAttached,
        SupervisorListenerDetached,
        ToolCallDelta,
        ToolCallResult,
        ToolCallStarted,
        TransportAudioDelivered,
        TransportDegraded,
        TTSAudio,
        TTSMarkers,
        TurnEnded,
        TurnStarted,
        VADStartSpeaking,
        VADStopSpeaking,
        VoicemailDetected,
    )
    from easycat.helpers import (
        arun,
        attach_runtime_feedback,
        require_env,
        run,
        wait_for_shutdown_signal,
    )
    from easycat.journal import JournalRecordKind
    from easycat.providers import (
        EchoCanceller,
        EventBusBindable,
        NoiseReducer,
        STTProvider,
        Transport,
        TTSProvider,
        VADProvider,
    )
    from easycat.server.browser import (
        run_webrtc_config_server,
        serve_webrtc_config_sessions,
    )
    from easycat.server.session_manager import SessionManager
    from easycat.server.supervisor import SessionAudioBroadcaster
    from easycat.session._session import Session
    from easycat.session._types import SessionConfig
    from easycat.session.actions import SessionActions
    from easycat.session.turn_manager import TurnManagerConfig, TurnMode
    from easycat.smart_turn import SmartTurnConfig
    from easycat.stt.factory import (
        available_stt_providers,
        create_stt,
        register_stt_provider,
    )
    from easycat.telephony.call_identity import CallIdentity
    from easycat.telephony.session_actions import TwilioSessionActionConfig
    from easycat.text.processors import (
        MarkdownStripProcessor,
        PauseProcessor,
        PhoneticReplacementProcessor,
        default_pronunciation_processors,
    )
    from easycat.transports.local import LocalTransportConfig
    from easycat.transports.telnyx import TelnyxConnectionTransport
    from easycat.transports.twilio import TwilioConnectionTransport
    from easycat.transports.webrtc_config import (
        ICEServer,
        WebRTCTransportConfig,
    )
    from easycat.transports.websocket import (
        WebSocketConnectionTransport,
        WebSocketTransportConfig,
    )
    from easycat.transports.webtransport import (
        WebTransportConnectionTransport,
        WebTransportServer,
        WebTransportTransportConfig,
    )
    from easycat.tts.factory import (
        available_tts_providers,
        create_tts,
        register_tts_provider,
    )
    from easycat.vad import (
        VADConfig,
        available_vad_providers,
        create_vad,
        register_vad_provider,
    )


def __getattr__(name: str):  # PEP 562
    """Lazy re-export dispatcher. Runs once per attribute per session."""
    if name == _VERSION_ATTR:
        from importlib.metadata import PackageNotFoundError, version

        try:
            value = version("easycat")
        except PackageNotFoundError:
            # A source checkout imported without installation has no package
            # metadata. Published wheels and normal editable installs always do.
            value = "0+unknown"
        globals()[name] = value
        return value

    try:
        module_path, attr = _LAZY_ATTR[name]
    except KeyError:
        raise AttributeError(f"module 'easycat' has no attribute {name!r}") from None
    module = importlib.import_module(module_path)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(list(globals()) + list(_LAZY_ATTR) + [_VERSION_ATTR]))


__all__ = sorted(_LAZY_ATTR)  # noqa: PLE0605 exports are generated from the public registry
