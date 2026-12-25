"""The config objects and factories a newcomer sees first.

:class:`EasyConfig` describes a bot with audio and :class:`TextSessionConfig` one
without. Both only collect settings: they describe the bot as a
:class:`~easycat.app.VoiceApp`, :func:`easycat.session._resolve.resolve` makes every
choice left open, and
:func:`create_session` and :func:`create_text_session` hand the result to
:func:`easycat.session._build.build`.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, Unpack
from urllib.parse import urlparse

from easycat._internal.credentials import has_usable_credential
from easycat._internal.logging import enable_console_logging
from easycat._internal.numeric import require_probability
from easycat._internal.session_id import validate_session_id
from easycat.agents.runner import AgentRunnerConfig
from easycat.app import VoiceApp
from easycat.audio.echo_cancellation import EchoCancellationConfig
from easycat.audio.noise_reduction import NoiseReducerConfig
from easycat.errors import EasyConfigError
from easycat.providers import (
    EchoCanceller,
    NoiseReducer,
    STTProvider,
    Transport,
    TTSProvider,
    VADProvider,
)
from easycat.session._build import build
from easycat.session._resolve import Resolved, resolve
from easycat.session.actions import SessionActionExecutor, SessionActions
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnTakingConfig
from easycat.smart_turn import SmartTurnConfig
from easycat.telephony.config import TelephonyConfig
from easycat.text.processors import LLMOutputProcessor
from easycat.timeouts import TimeoutConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.telnyx import TelnyxTransportConfig
from easycat.transports.twilio import TwilioTransportConfig
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport import WebTransportTransportConfig
from easycat.vad import VADConfig

if TYPE_CHECKING:
    from easycat.session._session import Session
    from easycat.telephony.compliance import DNCStore

logger = logging.getLogger("easycat.config")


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


class _AgentSessionKwargs(TypedDict, total=False):
    """The fields of :class:`TextSessionConfig`, for type checkers and editors."""

    agent: Any
    agent_model: str | None
    remote_agent_api_key: str | None
    agent_runner: AgentRunnerConfig | None
    wrap_agent: bool
    mcp_servers: list[str] | None
    debug: Literal["off", "light", "full"]
    slow_handler_threshold_s: float | None
    handler_error_policy: Literal["continue", "raise"]
    journal_capacity: int
    journal_redaction: Literal["secrets", "pii"]
    journal_retention: Literal["archive", "delete"]
    warmup: bool
    capture_audio: bool | Callable[[], bool]
    capture_aec_reference: bool
    emergency_export: bool
    data_dir: str | Path | None
    timeouts: TimeoutConfig
    session_id: str | None
    record_to: str | Path | None


class _EasyConfigPresetKwargs(_AgentSessionKwargs, total=False):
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
    turn_taking: TurnTakingConfig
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
    # :class:`AgentBridge` and want to drive it without the
    # ``AgentRunner`` defaults — useful for tests and for bridges that
    # implement their own retry/timeout policy.
    wrap_agent: bool = True
    mcp_servers: list[str] | None = None
    debug: Literal["off", "light", "full"] = "light"
    slow_handler_threshold_s: float | None = 0.005
    handler_error_policy: Literal["continue", "raise"] = "continue"
    journal_capacity: int = 10_000
    journal_redaction: Literal["secrets", "pii"] = "secrets"
    journal_retention: Literal["archive", "delete"] = "archive"
    warmup: bool = True
    capture_audio: bool | Callable[[], bool] = True
    capture_aec_reference: bool = False
    emergency_export: bool = False
    data_dir: str | Path | None = None
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    session_id: str | None = None
    # When set, every session exports a timestamped debug bundle to this
    # directory on stop, so a user who hits a real failure already has the bundle
    # on disk. Requires ``debug != "off"``, because the bundle comes from the journal.
    record_to: str | Path | None = None

    def _app(self, **translated: Any) -> VoiceApp:
        """Describe this bot. A field that ``VoiceApp`` has too passes straight through."""
        if self.session_id is not None:
            try:
                validate_session_id(self.session_id)
            except ValueError as exc:
                raise EasyConfigError(str(exc)) from exc
        shared = {f.name for f in fields(VoiceApp)} & {f.name for f in fields(self)}
        settings = {name: getattr(self, name) for name in shared}
        settings["debug"] = DebugConfig(
            level=self.debug,
            data_dir=self.data_dir,
            journal_capacity=self.journal_capacity,
            redaction=self.journal_redaction,
            retention=self.journal_retention,
            capture_audio=self.capture_audio,
            capture_aec_reference=self.capture_aec_reference,
            emergency_export=self.emergency_export,
            slow_handler_threshold_s=self.slow_handler_threshold_s,
            handler_error_policy=self.handler_error_policy,
        )
        return VoiceApp(**{**settings, **translated})

    def _with_agent_settings(self, resolved: Resolved) -> Resolved:
        """Add the agent settings that ``VoiceApp`` does not have."""
        if isinstance(self.agent, str) and self.agent_model is None:
            url = urlparse(self.agent)
            if url.scheme in ("http", "https") and url.netloc:
                raise EasyConfigError(
                    "agent_model is required when agent is a URL string. "
                    "Set agent_model to the model identifier the remote "
                    "Responses API server should use."
                )
        return replace(
            resolved,
            agent_model=self.agent_model,
            remote_agent_api_key=self.remote_agent_api_key,
            wrap_agent=self.wrap_agent,
        )


@dataclass(kw_only=True)
class EasyConfig(_AgentSessionConfig):
    """Top-level configuration for EasyCat sessions.

    Fields:
        stt / tts: Speech provider selection. Accepts provider shortcut
            strings (for example ``"deepgram/nova-2"``), provider config
            dataclasses, or already-built provider instances that implement
            EasyCat's provider Protocols. Leave both unset with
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
        debug / journal_capacity / journal_redaction / journal_retention:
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
    stt: str | STTProvider | Any | None = None
    tts: str | TTSProvider | Any | None = None
    vad: VADConfig | VADProvider | str = field(default_factory=VADConfig)
    noise_reduction: NoiseReducerConfig | NoiseReducer | str | None = None
    echo_cancellation: EchoCancellationConfig | EchoCanceller | str | None = None
    enable_noise_reduction: bool = False
    enable_echo_cancellation: bool | None = None
    smart_turn: SmartTurnConfig | bool | None = None
    smart_turn_sensitivity: float | None = None
    transport: TransportConfig = field(default_factory=LocalTransportConfig)
    turn_taking: TurnTakingConfig = field(default_factory=TurnTakingConfig)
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

    def __post_init__(self) -> None:
        env_key = os.environ.get("OPENAI_API_KEY")
        if self.openai_api_key is None and has_usable_credential(env_key):
            self.openai_api_key = env_key

        # The smart-turn value picked below, and a copy of it. See _chosen_smart_turn.
        self._smart_turn_default: tuple[SmartTurnConfig, SmartTurnConfig] | None = None
        resolved = self._resolve()
        resolved.raise_first("missing-key")
        if self.debug != "off":
            enable_console_logging()

        self.stt, self.tts = resolved.stt, resolved.tts
        if not isinstance(self.vad, VADConfig):
            self.vad = resolved.vad
        if self.noise_reduction is not None:
            self.noise_reduction = resolved.noise_reduction
        self.echo_cancellation = self._switch_echo_cancellation(resolved.echo_cancellation)
        if self.smart_turn is None:
            self._smart_turn_default = (resolved.smart_turn, replace(resolved.smart_turn))
        self.smart_turn = resolved.smart_turn
        self._warned = _log_settings_warnings(resolved)

    def _resolve(self) -> Resolved:
        """Make every choice this config leaves open, for the fields as they are now."""
        app = self._app(
            stt="openai-realtime" if self.stt is None else self.stt,
            tts="openai" if self.tts is None else self.tts,
            noise_reduction=(
                self.enable_noise_reduction
                if self.noise_reduction is None
                else self.noise_reduction
            ),
            smart_turn=self._chosen_smart_turn(),
            telephony=self._telephony(),
        )
        resolved = resolve(app, self.transport, self._environ())
        if not self.auto_align_tts_output_to_transport:
            # A place without an audio format leaves the one of the TTS alone.
            resolved = replace(resolved, tts=resolve(app, None, self._environ()).tts)
        return self._with_agent_settings(resolved)

    def _telephony(self) -> TelephonyConfig | None:
        """The phone settings, with the two that this class has at the top level."""
        if self.dnc_list is None and self.caller_id_exposure == "tools_only":
            return self.telephony
        return replace(
            self.telephony or TelephonyConfig(),
            dnc_list=self.dnc_list,
            caller_id_exposure=self.caller_id_exposure,
        )

    def _environ(self) -> Mapping[str, str]:
        """The environment, with ``openai_api_key`` in place of ``OPENAI_API_KEY``."""
        if not has_usable_credential(self.openai_api_key):
            return os.environ
        return {**os.environ, "OPENAI_API_KEY": self.openai_api_key}

    def _switch_echo_cancellation(self, chosen: Any) -> Any:
        """Apply ``enable_echo_cancellation``, which a canceller with its own mind ignores."""
        switch = self.enable_echo_cancellation
        if switch is None:
            return chosen
        if isinstance(chosen, EchoCancellationConfig):
            return replace(chosen, enabled=switch)
        logger.warning(
            "enable_echo_cancellation=%s is ignored, because echo_cancellation= is a %s",
            switch,
            type(chosen).__name__,
        )
        return chosen

    def _chosen_smart_turn(self) -> Any:
        """Return the caller's smart-turn choice, or ``None`` while it is still the default.

        The default depends on ``stt``, which may change after construction. Editing
        the default in place counts as a choice, so the object is compared with a copy.
        """
        chosen: Any = self.smart_turn
        if self._smart_turn_default is not None:
            default, untouched = self._smart_turn_default
            if chosen is default and default == untouched:
                chosen = None
        if self.smart_turn_sensitivity is None:
            return chosen
        if chosen is None or isinstance(chosen, bool):
            chosen = SmartTurnConfig(enabled=chosen is not False)
        if not isinstance(chosen, SmartTurnConfig):
            return chosen
        if not chosen.enabled:
            raise EasyConfigError("smart_turn_sensitivity requires smart_turn=True.")
        try:
            value = require_probability("smart_turn_sensitivity", self.smart_turn_sensitivity)
        except ValueError as exc:
            raise EasyConfigError(str(exc)) from exc
        # A more sensitive bot accepts a less certain end of turn.
        return replace(chosen, threshold=1.0 - value)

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

        Next: browser needs a server process + the ``easycat[browser]``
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

        Next: phone needs a server process + the ``easycat[twilio]``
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
    """Configuration for a text-only session, which has no audio pipeline.

    It has the agent, debug, and journal fields of :class:`EasyConfig`. Only
    ``timeouts.agent_timeout`` applies, because there is no STT or TTS stage.
    """

    def __post_init__(self) -> None:
        self._resolve()

    def _resolve(self) -> Resolved:
        return self._with_agent_settings(resolve(self._app(), "text"))


def create_session(config: EasyConfig) -> Session:
    """Create a fully wired :class:`Session` from an :class:`EasyConfig`.

    ``config`` is read as it is now, so a field changed after construction counts,
    and it is never written to. Every collaborator subscribes to one ``EventBus``.

    The returned session is **not started**: subscribe events, attach a
    debugger, or register helpers first, then ``await session.start()`` or
    hand it to ``easycat.helpers.run_session``. See
    ``docs/reference/easyconfig.md`` for the field reference and
    ``docs/reference/session-lifecycle.md`` for start/stop semantics.

    Raises ``EasyConfigError`` for invalid app configuration and an
    :class:`easycat.errors.EasyCatError` when a selected
    provider's credentials or optional extra are missing.
    """
    resolved = config._resolve()
    resolved.raise_first("missing-agent", "missing-key")
    _log_settings_warnings(resolved, config._warned)
    return build(resolved, session_id=config.session_id)


def create_text_session(
    config: TextSessionConfig | None = None, **settings: Unpack[_AgentSessionKwargs]
) -> Session:
    """Create a text-only session, which answers :meth:`Session.send_text`.

    Pass a :class:`TextSessionConfig`, or its fields as keyword arguments, but not
    both. Use it to test an agent without audio, or for a text interface to the same
    bot. :meth:`Session.start` raises ``RuntimeError``, because there is no audio.

    ``record_to=`` works as it does on :class:`EasyConfig`: unless ``debug="off"``,
    stopping the session writes a debug bundle to that directory.
    """
    if config is None:
        config = TextSessionConfig(**settings)
    else:
        supplied = sorted(
            name
            for name, value in settings.items()
            if value != getattr(TextSessionConfig, name, None)
        )
        if supplied:
            raise EasyConfigError(
                "create_text_session() accepts either a TextSessionConfig or loose "
                "keyword arguments, not both; remove the config argument or these "
                f"keyword(s): {', '.join(supplied)}."
            )
    return build(config._resolve(), session_id=config.session_id)


def _log_settings_warnings(
    resolved: Resolved, already_logged: frozenset[str] = frozenset()
) -> frozenset[str]:
    """Log what is odd about the settings, once per config, and return it."""
    warnings = frozenset(
        str(problem) for problem in resolved.problems if problem.kind == "settings"
    )
    for warning in sorted(warnings - already_logged):
        logger.warning("%s", warning)
    return warnings
