"""The lightweight EasyCat config dataclasses — the first thing to read.

This is the "super easy" surface: the config dataclasses a newcomer sees
first, :class:`EasyConfig` and :class:`TextSessionConfig`. The telephony
settings nested under them live in :mod:`easycat.config._telephony_config`,
their checks in :mod:`easycat.config._validation`, and the lookup of provider
names and keys in :mod:`easycat.config._provider_configs`.

The session-building factories (:func:`create_session` /
:func:`create_text_session`) live in :mod:`easycat.config._factory`, and the
outbound/telephony runtime wiring lives in
:mod:`easycat.config._telephony_wiring` — both imported lazily so touching
:class:`EasyConfig` never drags in the Session class or the telephony stack.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, Unpack, cast

from easycat._credentials import has_usable_credential
from easycat.config._provider_configs import (
    _catalog_for,
    _catalog_provider_name,
    _normalize_smart_turn_config,
    _provider_display_name,
    _provider_requires_api_key,
    _resolve_named_provider_config,
    _stt_uses_native_endpointing,
    _with_resolved_api_key,
)
from easycat.config._telephony_config import TelephonyConfig
from easycat.config._validation import (
    _validate_common,
    _validate_on_agent_failure,
    _validate_timeouts,
)
from easycat.echo_cancellation import (
    EchoCancellationConfig,
    is_echo_canceller_config,
    parse_echo_canceller_string,
)
from easycat.errors import EASYCAT_E203, EasyConfigError
from easycat.integrations.agents._agent_runner import AgentRunnerConfig
from easycat.llm_output_processing import LLMOutputProcessor
from easycat.noise_reduction import NoiseReducerConfig, parse_noise_reducer_string
from easycat.providers import (
    EchoCanceller,
    NoiseReducer,
    STTProvider,
    Transport,
    TTSProvider,
    VADProvider,
)
from easycat.runtime.capabilities import default_echo_cancellation_enabled
from easycat.session._types import _validate_caller_id_exposure
from easycat.session.actions import SessionActionExecutor, SessionActions
from easycat.smart_turn import SmartTurnConfig
from easycat.stt.factory import STTConfig, STTProviderConfig, parse_stt_string
from easycat.stt.openai_realtime_provider import OpenAIRealtimeSTTConfig

# Lightweight, config-only dataclasses needed at *module* scope — for the
# ``TransportConfig`` union and ``field(default_factory=...)`` defaults. These
# submodule imports stay cheap because ``easycat.telephony`` /
# ``easycat.transports`` load their members lazily (PEP 562), so none of them
# drags in the rest of the telephony / transport stack. The heavier runtime
# classes (state machines, navigators, transport implementations, the outbound
# call manager, etc.) are imported lazily inside ``easycat.config._factory`` /
# ``easycat.config._telephony_wiring`` — so touching ``EasyConfig`` never pulls
# them in.
from easycat.timeouts import TimeoutConfig
from easycat.transports._webrtc_config import WebRTCTransportConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.telnyx_media import TelnyxTransportConfig
from easycat.transports.twilio_media import TwilioTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport import WebTransportTransportConfig
from easycat.tts.factory import TTSConfig, TTSProviderConfig, is_tts_config, parse_tts_string
from easycat.tts.openai_tts import OpenAITTSConfig
from easycat.turn_manager import TurnManagerConfig, TurnMode
from easycat.vad import VADConfig, parse_vad_string

if TYPE_CHECKING:
    # Annotation-only references to telephony runtime types. Kept out of the
    # module-level import set (which would re-trigger the telephony fan-out)
    # because ``from __future__ import annotations`` makes these lazy strings.
    from easycat.telephony.compliance import DNCStore

logger = logging.getLogger("easycat.config")

_MIN_VAD_PRE_ROLL_MARGIN_MS = 150


TransportConfig = (
    LocalTransportConfig
    | WebSocketTransportConfig
    | TwilioTransportConfig
    | TelnyxTransportConfig
    | WebRTCTransportConfig
    | WebTransportTransportConfig
    | Transport
)


# ── Session config dataclasses ───────────────────────────────────────


class _AgentSessionPresetKwargs(TypedDict, total=False):
    """Typed keyword surface shared by the audio-session presets.

    Keep this in field order with :class:`_AgentSessionConfig`. The mapping is
    used only for static checking; preset implementations still forward the
    original keyword dictionary into the dataclass constructor unchanged.
    """

    agent: Any
    agent_model: str | None
    remote_agent_api_key: str | None
    agent_runner: AgentRunnerConfig | None
    wrap_agent: bool
    mcp_servers: list[str] | None
    debug: Literal["off", "light", "full"]
    slow_handler_threshold_s: float | None
    handler_error_policy: Literal["continue", "raise"]
    journal_backend: Literal["sqlite", "sqlite+litestream", "libsql"]
    journal_capacity: int
    journal_redaction: Literal["secrets", "pii"]
    journal_retention: Literal["archive", "delete"]
    warmup: bool
    debugger_autolaunch: bool
    capture_audio: bool | Callable[[], bool]
    capture_aec_reference: bool
    emergency_export: bool
    data_dir: str | Path | None


class _EasyConfigPresetKwargs(_AgentSessionPresetKwargs, total=False):
    """Every keyword accepted by ``EasyConfig.mic/browser/phone``.

    Provider-bearing fields deliberately remain ``Any``. Third-party provider
    config classes are discovered at runtime and therefore cannot be represented
    by EasyCat's closed built-in config unions. All finite policy and scalar
    fields stay precise so editors can complete them and type checkers can catch
    misspellings, invalid literals, and wrong value types before startup.
    """

    openai_api_key: str | None
    stt: Any
    tts: Any
    vad: Any
    noise_reduction: Any
    echo_cancellation: Any
    enable_noise_reduction: bool
    enable_echo_cancellation: bool | None
    smart_turn: SmartTurnConfig | bool | None
    smart_turn_sensitivity: float | None
    transport: TransportConfig
    turn_taking: TurnManagerConfig
    timeouts: TimeoutConfig
    telephony: TelephonyConfig | None
    strip_markdown: bool
    auto_align_tts_output_to_transport: bool
    output_processors: Sequence[LLMOutputProcessor]
    session_actions: SessionActions | None
    action_executors: Sequence[SessionActionExecutor]
    greeting: str | None
    dnc_list: DNCStore | None
    caller_id_exposure: Literal["off", "system_message", "tools_only"]
    on_agent_failure: str | Callable[[Exception], str] | None
    session_id: str | None
    record_to: str | Path | None


@dataclass(kw_only=True)
class _AgentSessionConfig:
    """Agent and journal fields shared by audio and text configs."""

    agent: Any = None
    agent_model: str | None = None
    remote_agent_api_key: str | None = field(default=None, repr=False)
    agent_runner: AgentRunnerConfig | None = None
    # When True (default), a plain ``async run(text) -> str`` agent is
    # auto-wrapped in :class:`AgentRunner` so it gets timeout, history,
    # and cancellation handling out of the box.  Set to ``False`` only
    # when you are passing in a fully-constructed
    # :class:`ExternalAgentBridge` and want to drive it without the
    # ``AgentRunner`` defaults — useful for tests and for bridges that
    # implement their own retry/timeout policy.
    wrap_agent: bool = True
    mcp_servers: list[str] | None = None
    debug: Literal["off", "light", "full"] = "light"
    slow_handler_threshold_s: float | None = 0.005
    handler_error_policy: Literal["continue", "raise"] = "continue"
    journal_backend: Literal["sqlite", "sqlite+litestream", "libsql"] = "sqlite"
    journal_capacity: int = 10_000
    journal_redaction: Literal["secrets", "pii"] = "secrets"
    journal_retention: Literal["archive", "delete"] = "archive"
    warmup: bool = True
    debugger_autolaunch: bool = False
    capture_audio: bool | Callable[[], bool] = True
    capture_aec_reference: bool = False
    emergency_export: bool = False
    data_dir: str | Path | None = None

    def _validate_common_fields(self) -> None:
        """Revalidate mutable fields at each public session-build boundary."""
        _validate_common(
            debug=self.debug,
            slow_handler_threshold_s=self.slow_handler_threshold_s,
            handler_error_policy=self.handler_error_policy,
            journal_backend=self.journal_backend,
            journal_capacity=self.journal_capacity,
            journal_redaction=self.journal_redaction,
            journal_retention=self.journal_retention,
            mcp_servers=self.mcp_servers,
            session_id=getattr(self, "session_id", None),
            agent=self.agent,
            agent_model=self.agent_model,
            capture_audio=self.capture_audio,
        )


@dataclass(kw_only=True)
class EasyConfig(_AgentSessionConfig):
    """Top-level configuration for EasyCat sessions.

    Fields:
        stt / tts: Speech provider selection. Accepts provider shortcut
            strings (for example ``"deepgram/nova-2"``), concrete provider
            config dataclasses, named ``STTProviderConfig`` /
            ``TTSProviderConfig`` wrappers, or already-built provider instances
            that implement EasyCat's provider Protocols. Leave both unset with
            ``openai_api_key`` (or ``OPENAI_API_KEY``) to use the default OpenAI
            realtime STT + TTS chain.
        vad: A built-in/registered shortcut string, ``VADConfig``, registered
            config, or live ``VADProvider``.
        noise_reduction: A built-in/registered shortcut string,
            ``NoiseReducerConfig``, registered config, or live ``NoiseReducer``.
        echo_cancellation: A built-in/registered shortcut string,
            ``EchoCancellationConfig``, registered config, or live
            ``EchoCanceller``.
        smart_turn / smart_turn_sensitivity: Optional semantic end-of-turn
            detection.
        session_id: Optional caller-supplied runtime session id. When unset,
            EasyCat generates a ``session-...`` id.
        data_dir: Optional root for this session's journals and artifacts.
            When unset, the runtime falls back to ``EASYCAT_DATA_DIR`` or
            ``.easycat``.
        debug / journal_backend / journal_capacity / journal_redaction /
        journal_retention:
            Debug-journal settings.
        slow_handler_threshold_s / handler_error_policy: Inline EventBus
            diagnostics and failure handling.
        greeting / dnc_list / caller_id_exposure: Conversation and telephony
            policies.
        mcp_servers: Optional list of MCP server URIs whose tools the agent
            can call, on top of any servers it was built with.  Accepted
            schemes: ``stdio://``, ``sse://``, ``http://``, ``https://``.
            Read by OpenAI Agents SDK agents, PydanticAI agents, and custom
            workflows.  Frozen per session — mid-session changes are not
            supported.
    """

    openai_api_key: str | None = field(default=None, repr=False)
    stt: STTConfig | STTProviderConfig | STTProvider | str | None = None
    tts: TTSConfig | TTSProviderConfig | TTSProvider | str | None = None
    vad: VADConfig | VADProvider | str = field(default_factory=VADConfig)
    noise_reduction: NoiseReducerConfig | NoiseReducer | str | None = None
    echo_cancellation: EchoCancellationConfig | EchoCanceller | str | None = None
    enable_noise_reduction: bool = False
    enable_echo_cancellation: bool | None = None
    smart_turn: SmartTurnConfig | bool | None = None
    smart_turn_sensitivity: float | None = None
    transport: TransportConfig = field(default_factory=LocalTransportConfig)
    turn_taking: TurnManagerConfig = field(default_factory=TurnManagerConfig)
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    telephony: TelephonyConfig | None = None
    strip_markdown: bool = False
    auto_align_tts_output_to_transport: bool = True
    output_processors: Sequence[LLMOutputProcessor] = ()
    session_actions: SessionActions | None = None
    action_executors: Sequence[SessionActionExecutor] = ()
    greeting: str | None = None
    dnc_list: DNCStore | None = None
    caller_id_exposure: Literal["off", "system_message", "tools_only"] = "tools_only"
    on_agent_failure: str | Callable[[Exception], str] | None = None
    session_id: str | None = None
    # When set, every session exports a timestamped debug bundle to this
    # directory on stop/shutdown — the "always be recording" flow so a
    # user who hits a real failure already has the bundle saved to disk
    # without flipping any switch.  Requires ``debug != "off"`` so the
    # journal actually exists.
    record_to: str | Path | None = None

    def __post_init__(self) -> None:
        self._validate_common_fields()
        _validate_on_agent_failure(self.on_agent_failure)

        # Pick up OPENAI_API_KEY for the zero-config case so a bare
        # ``EasyConfig(agent=...)`` works when the env var is set —
        # the standard OpenAI SDK convention.  Resolved before string
        # parsing so ``stt="openai-realtime"`` honors the env var
        # without needing to be passed explicitly.
        if self.openai_api_key is None:
            env_key = os.getenv("OPENAI_API_KEY")
            if has_usable_credential(env_key):
                self.openai_api_key = env_key

        # Resolve string-keyed provider shortcuts ("deepgram/flux" →
        # DeepgramSTTConfig(...)) before any downstream validation. Typed
        # configs still take precedence — users can pass a concrete
        # DeepgramSTTConfig and keep full control. A programmatic
        # ``openai_api_key`` is passed directly to the parser as a
        # per-call credential override, avoiding process-global
        # ``os.environ`` mutation during config construction.
        api_key_overrides = (
            {"OPENAI_API_KEY": self.openai_api_key}
            if has_usable_credential(self.openai_api_key)
            else None
        )
        self._resolve_provider_shortcuts(api_key_overrides)

        if has_usable_credential(self.openai_api_key):
            if self.stt is None:
                # Default to the Realtime WebSocket STT: audio is streamed
                # as it arrives (sub-second stop-to-final), versus the
                # batch ``/v1/audio/transcriptions`` endpoint which waits
                # for end-of-turn to upload the whole utterance.
                self.stt = OpenAIRealtimeSTTConfig(api_key=self.openai_api_key)
            if self.tts is None:
                self.tts = OpenAITTSConfig(api_key=self.openai_api_key)

        # Normalize smart-turn AFTER string STT shortcuts resolve to a typed
        # config.  The mic-preset default skips provider-side-endpointing STTs
        # (Deepgram Flux, Cartesia ink-2, ElevenLabs realtime VAD), which can
        # arrive either typed or as a ``"provider/model"`` string spec — only
        # recognizable once ``parse_stt_string`` has run above.  Computing it
        # before string resolution left the string form with smart-turn (and a
        # Silero VAD) on, diverging from the typed form.
        self._smart_turn_default: SmartTurnConfig | None = None
        self._smart_turn_default_snapshot: SmartTurnConfig | None = None
        self._renormalize_smart_turn()

        # Catalog membership (not an isinstance against the built-in
        # ``TTSConfig`` union) so third-party configs registered via
        # ``register_tts_provider`` take the same alignment path.
        if is_tts_config(self.tts) and self.auto_align_tts_output_to_transport:
            from ._tts_alignment import align_tts_config_to_transport

            self.tts = align_tts_config_to_transport(cast(TTSConfig, self.tts), self.transport)
        if self.echo_cancellation is None:
            self.echo_cancellation = self._default_echo_cancellation_for_transport()
        elif self.enable_echo_cancellation is not None:
            if isinstance(self.echo_cancellation, EchoCancellationConfig):
                # Fold the explicit flag into the supplied config object so
                # ``enable_echo_cancellation`` is not silently dropped.
                self.echo_cancellation = replace(
                    self.echo_cancellation, enabled=self.enable_echo_cancellation
                )
            elif is_echo_canceller_config(self.echo_cancellation):
                logger.warning(
                    "enable_echo_cancellation=%s ignored because a registered "
                    "echo-canceller config was supplied via echo_cancellation=",
                    self.enable_echo_cancellation,
                )
            else:
                # Pre-built ``EchoCanceller`` instance: the flag cannot be
                # folded in, so warn on the conflict rather than ignore it.
                logger.warning(
                    "enable_echo_cancellation=%s ignored because a pre-built "
                    "EchoCanceller instance was supplied via echo_cancellation=",
                    self.enable_echo_cancellation,
                )
        if self.debug in ("light", "full"):
            self._apply_debug_defaults()
        self._warn_if_vad_pre_roll_is_too_short()
        self._validate()

    def _validate_for_session(self) -> None:
        """Validate mutable config immediately before allocating session resources."""
        self._validate_common_fields()
        _validate_on_agent_failure(self.on_agent_failure)
        _validate_timeouts(self.timeouts)
        if self.agent is None:
            raise EasyConfigError(
                "agent is required for an audio session. Pass agent=... to EasyConfig."
            )
        api_key_overrides = (
            {"OPENAI_API_KEY": self.openai_api_key}
            if has_usable_credential(self.openai_api_key)
            else None
        )
        self._resolve_provider_shortcuts(api_key_overrides)
        self._renormalize_smart_turn()
        self.turn_taking.validate()
        if self.telephony is not None:
            if not isinstance(self.telephony, TelephonyConfig):
                raise EasyConfigError("telephony must be a TelephonyConfig instance or None.")
            self.telephony.validate()
        self._validate()

    def _smart_turn_is_untouched_default(self) -> bool:
        """Whether ``smart_turn`` still holds exactly the value this class chose.

        Identity alone is not enough: ``SmartTurnConfig`` is a mutable
        dataclass and editing it in place (``cfg.smart_turn.enabled = False``,
        ``cfg.smart_turn.threshold = 0.8``) is a supported style that keeps the
        same object.  Comparing against a snapshot taken when the default was
        synthesized distinguishes "never touched" from "edited in place", so an
        in-place override is not silently rebuilt away.
        """
        default = self._smart_turn_default
        return (
            default is not None
            and self.smart_turn is default
            and default == self._smart_turn_default_snapshot
        )

    def _renormalize_smart_turn(self) -> None:
        """Re-resolve smart-turn against the current ``stt`` and ``transport``.

        ``__post_init__`` materializes the ``smart_turn=None`` default into a
        concrete :class:`SmartTurnConfig`, which erases the "left unset"
        signal the default depends on.  ``create_session`` calls
        ``_validate_for_session`` precisely so mutations made after
        construction are honored, and the STT shortcut is re-resolved there —
        but smart-turn was not, so switching ``cfg.stt`` to a
        provider-side-endpointing provider (``"deepgram/flux"``) left the mic
        preset's smart-turn on.  ``_should_auto_turn_from_stt_final`` then
        returns False, EasyCat's own VAD keeps running alongside the
        provider's, and the turn double-endpoints (duplicate ``STTFinal``,
        stalled classification gate).  gh 1027.

        Only an *untouched* default is re-derived, so any explicit choice —
        passed at construction, reassigned afterwards, or edited in place —
        stays authoritative.
        """
        raw: SmartTurnConfig | bool | None = self.smart_turn
        if self._smart_turn_is_untouched_default():
            raw = None
        resolved = _normalize_smart_turn_config(
            raw,
            sensitivity=self.smart_turn_sensitivity,
            transport=self.transport,
            stt_native_endpointing=_stt_uses_native_endpointing(self.stt),
        )
        self.smart_turn = resolved
        if raw is None:
            self._smart_turn_default = resolved
            self._smart_turn_default_snapshot = replace(resolved)
        else:
            self._smart_turn_default = None
            self._smart_turn_default_snapshot = None

    def _warn_if_vad_pre_roll_is_too_short(self) -> None:
        """Surface VAD/pre-roll combinations that can clip utterance onset."""
        if not isinstance(self.vad, VADConfig) or self.turn_taking.mode != TurnMode.VAD:
            return
        smart_turn_enabled = (
            isinstance(self.smart_turn, SmartTurnConfig) and self.smart_turn.enabled
        )
        voicemail_vad_enabled = bool(self.telephony and self.telephony.enable_voicemail_detector)
        if (
            _stt_uses_native_endpointing(self.stt)
            and not smart_turn_enabled
            and not voicemail_vad_enabled
        ):
            # This is the same native-endpointing path that
            # _should_auto_turn_from_stt_final() uses to disable EasyCat's VAD
            # stage. Neither pre-roll nor min_speech_duration participates.
            return
        required_ms = self.vad.min_speech_duration_ms + _MIN_VAD_PRE_ROLL_MARGIN_MS
        if self.turn_taking.pre_roll_ms >= required_ms:
            return
        logger.warning(
            "turn_taking.pre_roll_ms=%d is shorter than "
            "vad.min_speech_duration_ms=%d plus the %d ms onset margin; "
            "the start of each utterance may be clipped. Increase pre_roll_ms "
            "to at least %d or lower min_speech_duration_ms.",
            self.turn_taking.pre_roll_ms,
            self.vad.min_speech_duration_ms,
            _MIN_VAD_PRE_ROLL_MARGIN_MS,
            required_ms,
        )

    def _resolve_provider_shortcuts(self, api_key_overrides: dict[str, str] | None) -> None:
        """Resolve every named audio-stage provider before validation/planning."""
        if isinstance(self.stt, str):
            self.stt = parse_stt_string(self.stt, api_key_overrides=api_key_overrides)
        elif isinstance(self.stt, STTProviderConfig):
            self.stt = _resolve_named_provider_config(
                self.stt,
                "STT",
                api_key_overrides,
            )
        if isinstance(self.tts, str):
            self.tts = parse_tts_string(self.tts, api_key_overrides=api_key_overrides)
        elif isinstance(self.tts, TTSProviderConfig):
            self.tts = _resolve_named_provider_config(
                self.tts,
                "TTS",
                api_key_overrides,
            )
        if isinstance(self.vad, str):
            self.vad = parse_vad_string(self.vad)
        if isinstance(self.noise_reduction, str):
            self.noise_reduction = parse_noise_reducer_string(self.noise_reduction)
        if isinstance(self.echo_cancellation, str):
            self.echo_cancellation = parse_echo_canceller_string(self.echo_cancellation)

    def _default_echo_cancellation_for_transport(self) -> EchoCancellationConfig:
        # ``enable_echo_cancellation`` is tri-state: None means "use the
        # transport default" (auto-enable for transports that typically have
        # a speaker loopback), while True/False explicitly force the flag
        # on or off regardless of transport.
        if self.enable_echo_cancellation is None:
            enable_aec = default_echo_cancellation_enabled(self.transport)
        else:
            enable_aec = self.enable_echo_cancellation
        return EchoCancellationConfig(enabled=enable_aec)

    def _apply_debug_defaults(self) -> None:
        """Enable console logging when debug mode is active.

        ``EASYCAT_LOG_LEVEL`` (``debug|info|warning|error``) overrides
        the default level so users can keep ``debug="light"`` wiring on
        while dialling the log verbosity up or down without code
        changes — mirrors ``LIVEKIT_LOG_LEVEL`` / ``UVICORN_LOG_LEVEL``.
        The default is INFO (matching :func:`easycat.run`); DEBUG is only
        selected when ``EASYCAT_LOG_LEVEL`` explicitly requests it.
        """
        from easycat._logging import enable_console_logging

        enable_console_logging()
        level = logging.getLogger("easycat").level
        logger.debug("EasyCat debug mode enabled (level=%s)", logging.getLevelName(level))

    def _validate(self) -> None:
        try:
            _validate_caller_id_exposure(self.caller_id_exposure)
        except ValueError as exc:
            raise EasyConfigError(str(exc)) from exc
        # The #1 first-run mistake: no key resolved and nothing
        # configured.  Route it through the error catalog so the user
        # sees the missing env var (and its fix) instead of a symptom
        # they never touched.
        if (self.stt is None or self.tts is None) and not has_usable_credential(
            self.openai_api_key
        ):
            raise EASYCAT_E203(var="OPENAI_API_KEY")
        if self.stt is None:
            raise EasyConfigError("STT configuration is required.")
        if self.tts is None:
            raise EasyConfigError("TTS configuration is required.")
        provider_configs: tuple[tuple[Literal["stt", "tts"], Literal["STT", "TTS"]], ...] = (
            ("stt", "STT"),
            ("tts", "TTS"),
        )
        # A programmatic ``openai_api_key`` overrides ``OPENAI_API_KEY`` for
        # typed configs exactly as it does for string/wrapper specs.
        api_key_overrides = (
            {"OPENAI_API_KEY": self.openai_api_key}
            if has_usable_credential(self.openai_api_key)
            else {}
        )
        for attr, kind in provider_configs:
            cfg = getattr(self, attr)
            if _provider_requires_api_key(cfg, kind) and not has_usable_credential(
                getattr(cfg, "api_key", None)
            ):
                # Also check the credential override and ambient env var so
                # typed configs match string/wrapper (gh 1018).
                provider_name = _catalog_provider_name(cfg, kind)
                env_var = (
                    _catalog_for(kind).env_vars.get(provider_name)
                    if provider_name is not None
                    else None
                )
                resolved_key = (
                    (api_key_overrides.get(env_var) or os.getenv(env_var)) if env_var else None
                )
                if has_usable_credential(resolved_key):
                    # Inject the resolved credential so create_session
                    # succeeds (gh 1041 review).  Store it on a copy: the
                    # caller's config may be a shared default reused across
                    # EasyConfigs with different ``openai_api_key`` values.
                    cfg = _with_resolved_api_key(cfg, resolved_key)
                    setattr(self, attr, cfg)
                    if has_usable_credential(getattr(cfg, "api_key", None)):
                        continue
                name = _provider_display_name(cfg, kind)
                raise EasyConfigError(f"{name} requires an API key.")

    # ── Factory presets ──────────────────────────────────────────
    #
    # Classmethod shortcuts that pick sensible transport defaults for
    # the three canonical deployment surfaces (local mic / browser /
    # phone) and the text REPL used for agent iteration.  Users can
    # still override any field via keyword argument — the preset only
    # fills the transport default when the caller didn't supply one.

    @classmethod
    def mic(cls, **kwargs: Unpack[_EasyConfigPresetKwargs]) -> EasyConfig:
        """Local-microphone preset — the default developer setup.

        Next: pass ``stt=``/``tts=`` to swap providers by shortcut string,
        config dataclass, or provider instance. String/config providers need
        that provider's API key **and** its extra, e.g.
        ``stt="deepgram/nova-2"`` needs ``DEEPGRAM_API_KEY`` +
        ``easycat[deepgram]``. Pass ``vad=`` to pin or replace voice activity
        detection; use ``browser()``/``phone()`` to serve the same bot on
        another surface.
        """
        kwargs.setdefault("transport", LocalTransportConfig())
        return cls(**kwargs)

    @classmethod
    def browser(cls, **kwargs: Unpack[_EasyConfigPresetKwargs]) -> EasyConfig:
        """WebRTC-in-the-browser preset.

        Enables echo cancellation by default because browser clients
        loop transport audio back through the mic.

        Next: browser needs a server process + the ``easycat[webrtc]``
        extra — see ``examples/webrtc_server.py``.  Swapping ``stt=``/
        ``tts=`` accepts shortcut strings, config dataclasses, or provider
        instances; string/config providers need that provider's API key
        **and** its extra (e.g. ``stt="deepgram/nova-2"`` →
        ``DEEPGRAM_API_KEY`` + ``easycat[deepgram]``). Pass ``vad=`` to
        pin or replace voice activity detection.
        """
        kwargs.setdefault("transport", WebRTCTransportConfig())
        kwargs.setdefault("enable_echo_cancellation", True)
        return cls(**kwargs)

    @classmethod
    def phone(
        cls,
        provider: Literal["twilio", "telnyx"] = "twilio",
        **kwargs: Unpack[_EasyConfigPresetKwargs],
    ) -> EasyConfig:
        """Inbound telephony preset.

        Uses the Twilio Media Streams transport by default (``provider="twilio"``);
        pass ``provider="telnyx"`` for the Telnyx media-streams transport. Echo-
        cancel stays on its tri-state default (off for PSTN, which has no
        loopback).

        Next: phone needs a server process + the ``easycat[telephony]``
        (Twilio) or ``easycat[telnyx]`` extra — see ``examples/twilio_app.py``.
        Swapping ``stt=``/``tts=`` accepts shortcut strings, config dataclasses,
        or provider instances; string/config providers need that provider's API
        key **and** its extra (e.g. ``stt="deepgram/nova-2"`` →
        ``DEEPGRAM_API_KEY`` + ``easycat[deepgram]``). Pass ``vad=`` to pin or
        replace voice activity detection.
        """
        kwargs.setdefault(
            "transport",
            TelnyxTransportConfig() if provider == "telnyx" else TwilioTransportConfig(),
        )
        return cls(**kwargs)


@dataclass(kw_only=True)
class TextSessionConfig(_AgentSessionConfig):
    """Configuration for a text-only Session (no audio pipeline).

    Mirrors the shared debug-journal and agent fields of :class:`EasyConfig`
    (both inherit :class:`_AgentSessionConfig`) so ``create_session`` and
    ``create_text_session`` accept a single config object of the
    ``create_*(config)`` shape. Audio-only fields
    (``stt``/``tts``/``vad``/``transport``/etc.) have no analogue here
    because text sessions never enter the audio pipeline.
    ``record_to=`` mirrors :class:`EasyConfig`: when debug journaling is
    enabled, clean teardown exports a timestamped debug bundle to that
    directory.

    Validated by the same :func:`_validate_common` as :class:`EasyConfig`.
    """

    # Only ``agent_timeout`` applies: a text session has no STT or TTS stage.
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    session_id: str | None = None
    data_dir: str | Path | None = None
    # Match EasyConfig(record_to=...): text sessions can auto-export a
    # timestamped debug bundle on stop when debug journaling is enabled.
    record_to: str | Path | None = None

    def __post_init__(self) -> None:
        self._validate_common_fields()

    def _validate_for_session(self) -> None:
        """Revalidate a possibly mutated config before allocating resources."""
        self._validate_common_fields()
        _validate_timeouts(self.timeouts)

    @classmethod
    def from_kwargs(
        cls,
        config: TextSessionConfig | None,
        *,
        agent: Any = None,
        session_id: str | None = None,
        debug: Literal["off", "light", "full"] = "light",
        slow_handler_threshold_s: float | None = 0.005,
        handler_error_policy: Literal["continue", "raise"] = "continue",
        journal_backend: Literal["sqlite", "sqlite+litestream", "libsql"] = "sqlite",
        journal_capacity: int = 10_000,
        journal_redaction: Literal["secrets", "pii"] = "secrets",
        journal_retention: Literal["archive", "delete"] = "archive",
        warmup: bool | None = None,
        wrap_agent: bool = True,
        agent_runner: AgentRunnerConfig | None = None,
        agent_model: str | None = None,
        remote_agent_api_key: str | None = None,
        mcp_servers: list[str] | None = None,
        record_to: str | Path | None = None,
        capture_audio: bool | Callable[[], bool] = True,
        data_dir: str | Path | None = None,
        emergency_export: bool = False,
    ) -> TextSessionConfig:
        """Resolve the config-or-loose-kwargs calling convention to one config.

        :func:`create_text_session` accepts either a fully-built
        ``TextSessionConfig`` or the legacy loose keyword arguments. The two
        forms are mutually exclusive: passing a ``config`` together with any
        non-default loose keyword raises :class:`EasyConfigError`. Keeping the
        default table here, next to the dataclass fields it must track, keeps
        the factory body declarative and the field list maintained in one
        place.
        """
        if config is not None:
            loose = {
                "agent": (agent, None),
                "session_id": (session_id, None),
                "debug": (debug, "light"),
                "slow_handler_threshold_s": (slow_handler_threshold_s, 0.005),
                "handler_error_policy": (handler_error_policy, "continue"),
                "journal_backend": (journal_backend, "sqlite"),
                "journal_capacity": (journal_capacity, 10_000),
                "journal_redaction": (journal_redaction, "secrets"),
                "journal_retention": (journal_retention, "archive"),
                "warmup": (warmup, None),
                "wrap_agent": (wrap_agent, True),
                "agent_runner": (agent_runner, None),
                "agent_model": (agent_model, None),
                "remote_agent_api_key": (remote_agent_api_key, None),
                "mcp_servers": (mcp_servers, None),
                "record_to": (record_to, None),
                "capture_audio": (capture_audio, True),
                "data_dir": (data_dir, None),
                "emergency_export": (emergency_export, False),
            }
            supplied = [name for name, (value, default) in loose.items() if value != default]
            if supplied:
                raise EasyConfigError(
                    "create_text_session() accepts either a TextSessionConfig or loose "
                    "keyword arguments, not both; remove the config argument or these "
                    f"keyword(s): {', '.join(sorted(supplied))}."
                )
            return config
        return cls(
            agent=agent,
            session_id=session_id,
            debug=debug,
            slow_handler_threshold_s=slow_handler_threshold_s,
            handler_error_policy=handler_error_policy,
            journal_backend=journal_backend,
            journal_capacity=journal_capacity,
            journal_redaction=journal_redaction,
            journal_retention=journal_retention,
            warmup=True if warmup is None else warmup,
            wrap_agent=wrap_agent,
            agent_runner=agent_runner,
            agent_model=agent_model,
            remote_agent_api_key=remote_agent_api_key,
            mcp_servers=mcp_servers,
            record_to=record_to,
            capture_audio=capture_audio,
            data_dir=data_dir,
            emergency_export=emergency_export,
        )
