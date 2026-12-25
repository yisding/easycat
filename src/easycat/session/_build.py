"""Build a session from decisions already made.

:func:`build` constructs what :func:`easycat.session._resolve.resolve` chose, in a
fixed order, and closes what it has built when a later step fails. It decides
nothing: a rule about which part to use belongs in the resolver.

Optional packages load here, when the provider that needs one is constructed.
"""

from __future__ import annotations

import copy
import inspect
import logging
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, is_dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from easycat._internal.logging import warn_once
from easycat._internal.provider_catalog import inject_event_bus
from easycat._internal.provider_instances import (
    ECHO_CANCELLER_INSTANCE_METHODS,
    NOISE_REDUCER_INSTANCE_METHODS,
    STT_INSTANCE_METHODS,
    TTS_INSTANCE_METHODS,
    VAD_INSTANCE_METHODS,
    is_provider_instance,
)
from easycat.agents.factory import auto_adapt_agent, why_not_an_agent
from easycat.agents.runner import AgentRunner, AgentRunnerConfig, inject_agent_runtime
from easycat.audio.echo_cancellation import create_echo_canceller
from easycat.audio.noise_reduction import create_noise_reducer
from easycat.errors import EasyCatError, EasyConfigError
from easycat.events import CallInitiated, EventBus
from easycat.journal.artifacts import FilesystemArtifactStore, InMemoryArtifactStore
from easycat.journal.memory import InMemoryRingBuffer
from easycat.journal.record_contracts import validate_builtin_record
from easycat.journal.records import JournalRecordKind
from easycat.journal.sqlite import SqliteJournal
from easycat.providers import (
    Transport,
    bind_identity_sink_if_supported,
    is_active_provider,
    is_passthrough_provider,
    provider_version_info,
)
from easycat.session._emergency_export import install_emergency_export
from easycat.session._resolve import Resolved
from easycat.session._session import Session
from easycat.session._silent import NoopAgent
from easycat.session._types import SessionParts
from easycat.session.actions import EndCallAction
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnTakingConfig
from easycat.smart_turn import create_smart_turn
from easycat.stt.factory import create_stt
from easycat.telephony.call_identity import CallIdentity
from easycat.telephony.config import TelephonyConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.telnyx import TelnyxTransportConfig
from easycat.transports.twilio import TwilioTransportConfig
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport_config import WebTransportTransportConfig
from easycat.tts.factory import create_tts
from easycat.vad import create_vad

if TYPE_CHECKING:
    from easycat.telephony.wiring import TelephonyHelpers

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: The transports that a session builds from their config.
TRANSPORT_CONFIGS = (
    LocalTransportConfig,
    WebSocketTransportConfig,
    TwilioTransportConfig,
    TelnyxTransportConfig,
    WebRTCTransportConfig,
    WebTransportTransportConfig,
)

#: The settings a debug bundle shows on top of the debug settings.
_AUDIO_SETTINGS = (
    "stt",
    "tts",
    "vad",
    "noise_reduction",
    "echo_cancellation",
    "smart_turn",
    "turn_taking",
    "timeouts",
    "strip_markdown",
    "on_agent_failure",
)


def build(bot: Resolved, *, session_id: str | None = None) -> Session:
    """Build a session that is ready to start."""
    session_id = session_id or f"session-{uuid4().hex[:12]}"
    debug = bot.debug
    is_text = bot.where == "text"
    with ExitStack() as rollback:
        try:
            artifact_store, journal = _open_recording(rollback, debug, session_id)
        except (OSError, sqlite3.Error):
            logger.exception(
                "Session %s cannot be recorded on disk, so only its last records are kept, in "
                "memory. Run 'easycat doctor' to check the directory",
                session_id,
            )
            debug = replace(debug, level="light")
            artifact_store, journal = _open_recording(rollback, debug, session_id)
        bus = EventBus(
            slow_handler_threshold_s=debug.slow_handler_threshold_s,
            handler_error_policy=debug.handler_error_policy,
        )
        providers = Providers() if is_text else _providers(bot, bus, rollback)
        agent = _agent(bot)
        if journal is not None:
            _record_versions(journal, session_id, providers, agent)
        helpers = _telephony_helpers(bot, bus)
        phone = bot.telephony or TelephonyConfig()
        session = Session(
            SessionParts(
                stt=providers.stt,
                tts=providers.tts,
                vad=providers.vad,
                noise_reducer=providers.noise_reducer,
                echo_canceller=providers.echo_canceller,
                transport=providers.transport,
                agent=agent,
                event_bus=bus,
                turn_taking=_turn_taking(bot),
                timeout_config=bot.timeouts,
                journal=journal,
                artifact_store=artifact_store,
                journal_detail=debug.level,
                journal_redaction=debug.redaction,
                capture_audio=debug.capture_audio,
                capture_aec_reference=debug.capture_aec_reference,
                warmup=bot.warmup,
                record_to=bot.record_to,
                session_id=session_id,
                telephony_helpers=tuple(helpers.helpers) if helpers else (),
                audio_gate=_audio_gate(helpers),
                enable_vad=providers.vad is not None,
                enable_noise_reduction=is_active_provider(bot.noise_reduction),
                auto_turn_from_stt_final=bot.stt_ends_turns,
                strip_markdown=bot.strip_markdown,
                output_processors=bot.output_processors,
                on_agent_failure=bot.on_agent_failure,
                session_actions=bot.session_actions,
                action_executors=(*bot.action_executors, *_phone_action_executors(bot)),
                mcp_servers=bot.mcp_servers,
                caller_id_exposure=phone.caller_id_exposure,
                greeting=bot.greeting,
                greet_on_start=bot.greet_on_start,
                dnc_list=phone.dnc_list,
                runtime_mode="text_session" if is_text else "chained_pipeline",
            )
        )
        session._easycat_config = _settings_for_bundles(bot)
        session._data_dir = debug.data_dir
        if not is_text:
            _connect_call(session, providers.transport, helpers, bus)
            if bot.show_in_debugger:
                from easycat.debugger.dev import arm_dev_session

                arm_dev_session(session)
        if journal is not None and debug.emergency_export:
            install_emergency_export(session)
        rollback.pop_all()
        return session


# ── Rollback ─────────────────────────────────────────────────────────


def _close_on_failure(rollback: ExitStack, part: T) -> T:
    """Close ``part`` if a later step fails.

    Building is synchronous, so only a synchronous ``close()`` can run here. A provider
    with an asynchronous one opens nothing until the session starts.
    """
    close = getattr(part, "close", None)
    if callable(close) and not inspect.iscoroutinefunction(close):
        rollback.callback(_close_quietly, part, close)
    return part


def _close_quietly(part: Any, close: Callable[[], object]) -> None:
    """Close a part without hiding the failure that made it necessary."""
    try:
        close()
    except BaseException:
        logger.warning("Could not close %s after a failure", type(part).__name__, exc_info=True)


# ── Journal ──────────────────────────────────────────────────────────


def _open_recording(
    rollback: ExitStack, debug: DebugConfig, session_id: str
) -> tuple[Any, InMemoryRingBuffer | SqliteJournal | None]:
    """Open the places for the audio and for the records of the session."""
    artifact_store = _close_on_failure(rollback, _artifact_store(debug, session_id))
    journal = _close_on_failure(rollback, _journal(debug, session_id, artifact_store))
    return artifact_store, journal


def _artifact_store(
    debug: DebugConfig, session_id: str
) -> InMemoryArtifactStore | FilesystemArtifactStore | None:
    if debug.level == "off":
        return None
    if debug.level == "full":
        return FilesystemArtifactStore(session_id, data_dir=debug.data_dir)
    return InMemoryArtifactStore()


def _journal(
    debug: DebugConfig, session_id: str, artifact_store: Any
) -> InMemoryRingBuffer | SqliteJournal | None:
    if debug.level == "off":
        return None
    if debug.level == "full":
        journal = SqliteJournal(
            session_id,
            data_dir=debug.data_dir,
            retention_mode=debug.retention,
            redaction=debug.redaction,
        )
        logger.info("Journal: session=%s backend=sqlite path=%s", session_id, journal.db_path)
        return journal
    logger.info(
        "Journal: session=%s backend=in-memory capacity=%d", session_id, debug.journal_capacity
    )
    # The ring buffer drops an artifact with the last record that names it.
    return InMemoryRingBuffer(
        capacity=debug.journal_capacity, artifact_store=artifact_store, redaction=debug.redaction
    )


def _record_versions(journal: Any, session_id: str, providers: Providers, agent: Any) -> None:
    """Write one record that says which provider versions this session runs."""
    parts = {**vars(providers), "agent": agent}
    versions = {
        role: provider_version_info(part) for role, part in parts.items() if part is not None
    }
    kind = JournalRecordKind.EVENT
    validate_builtin_record(name="provider_versions", kind=kind, data=versions)
    journal.append(kind=kind, name="provider_versions", session_id=session_id, data=versions)


def _settings_for_bundles(bot: Resolved) -> SimpleNamespace:
    """Copy the settings that a debug bundle may show.

    A copy of a config does not follow a change the caller makes later. The configs
    still hold their keys here, and ``safe_config_snapshot`` masks them on export.
    """
    debug = bot.debug
    settings: dict[str, Any] = {
        "debug": debug.level,
        "journal_capacity": debug.journal_capacity,
        "journal_redaction": debug.redaction,
        "journal_retention": debug.retention,
        "capture_audio": debug.capture_audio,
        "warmup": bot.warmup,
        "record_to": bot.record_to,
    }
    if bot.where != "text":
        for name in _AUDIO_SETTINGS:
            settings[name] = getattr(bot, name)
    return SimpleNamespace(
        **{
            name: copy.copy(value) if is_dataclass(value) else value
            for name, value in settings.items()
        }
    )


# ── Providers ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Providers:
    """The built providers, which a text session does without."""

    stt: Any = None
    tts: Any = None
    transport: Any = None
    vad: Any = None
    noise_reducer: Any = None
    echo_canceller: Any = None


def _providers(bot: Resolved, bus: EventBus, rollback: ExitStack) -> Providers:
    def construct(create: Callable[[Any], Any], methods: Sequence[str], config: Any) -> Any:
        """Build a provider from its config, or use the one the caller built."""
        if is_provider_instance(config, methods):
            return config
        return create(inject_event_bus(config, bus))

    stt = construct(create_stt, STT_INSTANCE_METHODS, bot.stt)
    tts = construct(create_tts, TTS_INSTANCE_METHODS, bot.tts)
    try:
        vad = construct(create_vad, VAD_INSTANCE_METHODS, bot.vad)
    except (RuntimeError, ImportError, EasyCatError) as error:
        if not bot.stt_ends_turns:
            raise
        warn_once(
            logger,
            "No VAD could be built, so the caller cannot interrupt the bot while it "
            "thinks or speaks. The STT provider still ends the caller's turns. Cause: %s",
            error,
        )
        vad = None
    if bot.stt_ends_turns and is_passthrough_provider(vad):
        vad = None  # The caller injected a VAD that detects nothing, so there is none.
    _close_on_failure(rollback, vad)
    noise_reducer = None
    if bot.noise_reduction is not None:
        noise_reducer = construct(
            create_noise_reducer, NOISE_REDUCER_INSTANCE_METHODS, bot.noise_reduction
        )
        _close_on_failure(rollback, noise_reducer)
    echo_canceller = construct(
        create_echo_canceller, ECHO_CANCELLER_INSTANCE_METHODS, bot.echo_cancellation
    )
    _close_on_failure(rollback, echo_canceller)
    return Providers(
        stt=stt,
        tts=tts,
        vad=vad,
        noise_reducer=noise_reducer,
        echo_canceller=echo_canceller,
        transport=_transport(bot.where, bus),
    )


def _transport_factories() -> dict[type, Callable[[Any, EventBus], Any]]:
    """Map each transport config to its constructor. The transports load here, not on import."""
    from easycat.transports.local import LocalTransport
    from easycat.transports.telnyx import TelnyxTransport
    from easycat.transports.twilio import TwilioTransport
    from easycat.transports.webrtc import WebRTCTransport
    from easycat.transports.websocket import WebSocketTransport
    from easycat.transports.webtransport import WebTransportTransport

    return {
        LocalTransportConfig: lambda config, bus: LocalTransport(config),
        WebSocketTransportConfig: lambda config, bus: WebSocketTransport(config),
        TwilioTransportConfig: lambda config, bus: TwilioTransport(config=config, event_bus=bus),
        TelnyxTransportConfig: lambda config, bus: TelnyxTransport(config=config, event_bus=bus),
        WebRTCTransportConfig: lambda config, bus: WebRTCTransport(config),
        WebTransportTransportConfig: lambda config, bus: WebTransportTransport(config),
    }


def _transport(where: Any, bus: EventBus) -> Any:
    if isinstance(where, Transport):
        return where
    factory = _transport_factories().get(type(where))
    if factory is None:
        raise ValueError(
            f"Unsupported transport configuration type: {type(where).__name__!r}. "
            "Pass a known transport config or a transport instance implementing "
            "the connect/disconnect/receive_audio/send_audio contract."
        )
    return factory(where, bus)


def _turn_taking(bot: Resolved) -> TurnTakingConfig:
    detector = create_smart_turn(bot.smart_turn)
    if detector is None:
        return bot.turn_taking
    return replace(bot.turn_taking, endpoint_detector=detector)


# ── Agent ────────────────────────────────────────────────────────────


def _agent(bot: Resolved) -> Any:
    """Give the agent the interface the session calls, with a timeout and a history."""
    agent = bot.agent
    if agent is not None:
        agent = auto_adapt_agent(agent)
        inject_agent_runtime(
            agent,
            mcp_servers=bot.mcp_servers,
            session_actions=bot.session_actions,
        )
        if reason := why_not_an_agent(agent):
            raise EasyConfigError(reason)
    elif bot.where == "text":
        agent = NoopAgent()
    if agent is None or isinstance(agent, AgentRunner):
        return agent
    return AgentRunner(agent, bot.agent_runner or AgentRunnerConfig())


# ── Telephony ────────────────────────────────────────────────────────


def _telephony_helpers(bot: Resolved, bus: EventBus) -> TelephonyHelpers | None:
    if bot.telephony is None:
        return None
    from easycat.telephony.wiring import create_telephony_helpers

    return create_telephony_helpers(bus, bot.telephony)


def _phone_action_executors(bot: Resolved) -> Sequence[Any]:
    from easycat.telephony.wiring import create_action_executors

    executors = create_action_executors(
        bot.telephony, telnyx_api_key=getattr(bot.where, "telnyx_api_key", "")
    )
    if getattr(bot.where, "call_outlives_stream", False) and not any(
        executor.supports(EndCallAction()) for executor in (*bot.action_executors, *executors)
    ):
        logger.warning(
            "This session cannot hang up, because its phone provider keeps a call open when "
            "the audio stream closes. Set TelephonyConfig(telnyx_actions="
            "TelnyxSessionActionConfig(api_key=...))."
        )
    return executors


def _audio_gate(helpers: TelephonyHelpers | None) -> Callable[[], bool] | None:
    """Hold the bot's audio back while an outbound call is still being classified."""
    if helpers is None or helpers.state_machine is None:
        return None
    state_machine = helpers.state_machine
    return lambda: bool(state_machine.gate.is_buffering)


def _connect_call(
    session: Session, transport: Any, helpers: TelephonyHelpers | None, bus: EventBus
) -> None:
    """Tell the session who is on the line, and connect the outbound call helpers."""

    def on_identity(identity: CallIdentity | None) -> None:
        known = session._caller_id.private_identity
        if identity is not None:
            session.call_identity = identity if known is None else known.completed_by(identity)

    def on_call_initiated(event: CallInitiated) -> None:
        known = session._caller_id.private_identity
        if known is None or known.direction != "inbound":
            session.call_identity = CallIdentity(
                caller_number=event.to,
                called_number=event.from_,
                direction="outbound",
                call_sid=event.call_sid,
            )

    bind_identity_sink_if_supported(transport, on_identity)
    if helpers is not None and helpers.state_machine is not None:
        from easycat.telephony.wiring import wire_outbound_pipeline

        wire_outbound_pipeline(session, helpers, bus)
    session._subscribe_owned(CallInitiated, on_call_initiated)
