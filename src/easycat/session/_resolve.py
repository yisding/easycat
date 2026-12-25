"""Decide everything about a session before anything is built.

:func:`resolve` takes a description of a bot and the place it runs, and returns the
same settings with every choice made, plus the problems that would stop the bot
there. :func:`easycat.session._build.build` turns the result into a session.

Deciding has no side effects: no provider is built, no optional package is
imported, no socket or device is opened, and neither the description nor the
environment is changed. A value that is wrong on every machine raises a
``ValueError``, most often an ``EasyConfigError``. Something this machine lacks, such
as a key, is a :class:`Problem` instead, so that a caller can show them all at once.
"""

from __future__ import annotations

import copy
import os
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from easycat._internal.auth import EASYCAT_SERVE_TOKEN_ENV
from easycat._internal.env import is_truthy
from easycat._internal.extras import is_installed
from easycat._internal.net import is_loopback_host, normalize_auth_token
from easycat._internal.provider_catalog import ProviderCatalog
from easycat.agents.factory import is_reusable_agent_spec
from easycat.agents.runner import AgentRunnerConfig
from easycat.audio.echo_cancellation import _CATALOG as ECHO_CANCELLERS
from easycat.audio.echo_cancellation import EchoCancellationConfig
from easycat.audio.format import AudioFormat
from easycat.audio.noise_reduction import _CATALOG as NOISE_REDUCERS
from easycat.audio.noise_reduction import NoiseReducerConfig
from easycat.errors import EASYCAT_E202, EasyCatError, EasyConfigError
from easycat.providers import default_echo_cancellation_enabled, is_active_provider
from easycat.session._types import CallerIdExposure, _validate_caller_id_exposure
from easycat.session.actions import SessionActionExecutor, SessionActions
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnManagerConfig, TurnMode
from easycat.smart_turn import SmartTurnConfig
from easycat.stt.factory import _CATALOG as STT_PROVIDERS
from easycat.telephony.config import TelephonyConfig
from easycat.text.processors import LLMOutputProcessor
from easycat.timeouts import TimeoutConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.telnyx import TelnyxTransportConfig
from easycat.transports.twilio import TwilioTransportConfig
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport_config import WebTransportTransportConfig
from easycat.tts.factory import _CATALOG as TTS_PROVIDERS
from easycat.vad.factory import _CATALOG as VAD_PROVIDERS
from easycat.vad.factory import VADConfig

MCP_SCHEMES = ("stdio://", "sse://", "http://", "https://")

#: The settings that name a provider, and where each name is looked up.
_CATALOGS = {
    "stt": STT_PROVIDERS,
    "tts": TTS_PROVIDERS,
    "vad": VAD_PROVIDERS,
    "noise_reduction": NOISE_REDUCERS,
    "echo_cancellation": ECHO_CANCELLERS,
}

#: What a provider setting takes besides a name, a config from its catalog, or a
#: provider the caller built.
_OTHER_VALUES: dict[str, tuple[type, ...]] = {
    "stt": (),
    "tts": (),
    "vad": (VADConfig,),
    "noise_reduction": (bool, NoiseReducerConfig),
    "echo_cancellation": (bool, EchoCancellationConfig),
}

#: Speech is confirmed only after ``vad.min_speech_duration_ms``, and its first
#: sound starts a little earlier than the VAD's first loud frame.
_ONSET_MARGIN_MS = 150


# ── What goes in and what comes out ──────────────────────────────────


@dataclass(frozen=True, kw_only=True)
class Description:
    """A bot as its author wrote it. ``None`` leaves a choice to :func:`resolve`."""

    agent: Any = None
    stt: Any = "openai-realtime"
    tts: Any = "openai"
    vad: Any = None
    noise_reduction: Any = None
    echo_cancellation: Any = None
    greeting: str | None = None
    turn_taking: TurnManagerConfig = field(default_factory=TurnManagerConfig)
    smart_turn: SmartTurnConfig | bool | None = None
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    strip_markdown: bool = False
    output_processors: Sequence[LLMOutputProcessor] = ()
    on_agent_failure: str | Callable[[Exception], str] | None = None
    mcp_servers: Sequence[str] | None = None
    agent_runner: AgentRunnerConfig | None = None
    session_actions: SessionActions | None = None
    action_executors: Sequence[SessionActionExecutor] = ()
    telephony: TelephonyConfig | None = None
    dnc_list: Any = None
    caller_id_exposure: CallerIdExposure = "tools_only"
    debug: DebugConfig | Literal["off", "light", "full"] = "light"
    record_to: str | Path | None = None
    warmup: bool = True

    # Only EasyConfig and TextSessionConfig set these.
    agent_model: str | None = None
    remote_agent_api_key: str | None = field(default=None, repr=False)
    wrap_agent: bool = True
    align_tts_to_transport: bool = True


ProblemKind = Literal[
    "missing-agent", "missing-key", "missing-extra", "unsafe-bind", "not-shareable", "settings"
]


@dataclass(frozen=True)
class Problem:
    """One thing that stops the bot here or, for a warning, makes it work less well."""

    kind: ProblemKind
    #: The setting to change, by its name in the description, or ``"where"``.
    setting: str
    error: EasyCatError
    is_warning: bool = False

    def __str__(self) -> str:
        return self.error.message


@dataclass(frozen=True, kw_only=True)
class Resolved:
    """A description with every choice made.

    A provider field holds the config to build it from, its key included, or the
    provider the caller built. A provider whose key is missing stays as the caller
    wrote it, and ``problems`` says so. In a text session, which hears and says
    nothing, the provider fields are ``None``.
    """

    #: ``"text"``, or the transport or its config.
    where: Any
    agent: Any
    agent_model: str | None
    remote_agent_api_key: str | None = field(repr=False)
    wrap_agent: bool
    agent_runner: AgentRunnerConfig | None
    mcp_servers: tuple[str, ...]
    timeouts: TimeoutConfig
    on_agent_failure: str | Callable[[Exception], str] | None
    strip_markdown: bool
    output_processors: tuple[LLMOutputProcessor, ...]
    session_actions: SessionActions | None
    action_executors: tuple[SessionActionExecutor, ...]
    greeting: str | None
    telephony: TelephonyConfig | None
    dnc_list: Any
    caller_id_exposure: CallerIdExposure
    debug: DebugConfig
    #: Whether the session shows up in the developer debugger.
    show_in_debugger: bool
    record_to: str | Path | None
    warmup: bool

    stt: Any = None
    tts: Any = None
    vad: Any = None
    #: ``None`` when noise reduction is off.
    noise_reduction: Any = None
    echo_cancellation: Any = None
    smart_turn: SmartTurnConfig = field(default_factory=lambda: SmartTurnConfig(enabled=False))
    turn_taking: TurnManagerConfig = field(default_factory=TurnManagerConfig)
    #: The STT provider ends the caller's turns, and the VAD only notices barge-in.
    stt_ends_turns: bool = False

    problems: tuple[Problem, ...] = ()

    def raise_first(self, *kinds: ProblemKind) -> None:
        """Raise the first problem of these kinds that is not just a warning."""
        for problem in self.problems:
            if problem.kind in kinds and not problem.is_warning:
                raise problem.error


# ── The checklist ────────────────────────────────────────────────────


def resolve(
    bot: Description,
    where: Any,
    environ: Mapping[str, str] | None = None,
    *,
    shared: bool = False,
) -> Resolved:
    """Make every choice ``bot`` leaves open for a session that runs at ``where``.

    ``where`` is ``"text"``, a transport config, or a built transport. ``environ``
    replaces the process environment. ``shared`` says that many sessions will be
    built from this one description, which rules out objects that belong to one call.
    """
    env = os.environ if environ is None else environ
    resolved = Resolved(
        where=where,
        agent=_agent(bot.agent, bot.agent_model),
        agent_model=bot.agent_model,
        remote_agent_api_key=bot.remote_agent_api_key,
        wrap_agent=bot.wrap_agent,
        agent_runner=bot.agent_runner,
        mcp_servers=_mcp_servers(bot.mcp_servers),
        timeouts=_timeouts(bot.timeouts),
        on_agent_failure=_on_agent_failure(bot.on_agent_failure),
        strip_markdown=bot.strip_markdown,
        output_processors=tuple(bot.output_processors),
        session_actions=bot.session_actions,
        action_executors=tuple(bot.action_executors),
        greeting=bot.greeting,
        telephony=_telephony(bot.telephony),
        dnc_list=bot.dnc_list,
        caller_id_exposure=_caller_id_exposure(bot.caller_id_exposure),
        debug=_debug(bot.debug, env),
        show_in_debugger=_show_in_debugger(env),
        record_to=bot.record_to,
        warmup=bot.warmup,
    )
    problems: list[Problem] = []
    if where != "text":
        problems += _missing_agent(bot.agent)
        resolved = _with_audio(resolved, bot, env, problems)
    problems += _missing_extras(resolved)
    problems += _unsafe_bind(where)
    problems += _pre_roll_too_short(resolved)
    if shared:
        problems += [_not_shareable(setting) for setting in unshareable_settings(bot)]
    return replace(resolved, problems=tuple(problems))


def _with_audio(
    resolved: Resolved, bot: Description, env: Mapping[str, str], problems: list[Problem]
) -> Resolved:
    """Make the choices that only a session with audio has."""
    where = resolved.where
    stt = _with_key(STT_PROVIDERS, "stt", bot.stt, env, problems)
    tts = _with_key(TTS_PROVIDERS, "tts", bot.tts, env, problems)
    smart_turn = _smart_turn(bot.smart_turn, where, stt)
    turn_taking = _turn_taking(bot.turn_taking, smart_turn, problems)
    stt_ends_turns = _stt_ends_turns(stt, turn_taking, smart_turn, resolved.telephony)
    return replace(
        resolved,
        stt=stt,
        tts=_match_transport(tts, where) if bot.align_tts_to_transport else tts,
        smart_turn=smart_turn,
        turn_taking=turn_taking,
        stt_ends_turns=stt_ends_turns,
        vad=_vad(bot.vad, stt_ends_turns, env, problems),
        noise_reduction=_noise_reduction(bot.noise_reduction, env, problems),
        echo_cancellation=_echo_cancellation(bot.echo_cancellation, where, env, problems),
    )


# ── Providers ────────────────────────────────────────────────────────


def _with_key(
    catalog: ProviderCatalog,
    setting: str,
    given: Any,
    env: Mapping[str, str],
    problems: list[Problem],
    *,
    is_optional: bool = False,
) -> Any:
    """Turn a provider name into its config, and give a config its API key.

    A key in the config wins over the environment variable, and one found in the
    environment goes on a copy. An unknown name raises.
    """
    try:
        if isinstance(given, str):
            return catalog.parse_string(given, environ=env)
        return catalog.with_credential(given, environ=env)
    except EasyCatError as error:
        if error.code != "EASYCAT_E203":
            raise
        problems.append(Problem("missing-key", setting, error, is_optional))
        return given


def _match_transport(tts: Any, where: Any) -> Any:
    """Ask the TTS for the audio format the transport plays.

    The config does the work, because it knows which formats its provider returns.
    It keeps a format its author chose.
    """
    wanted = getattr(where, "preferred_tts_output_format", None)
    if not isinstance(wanted, AudioFormat):
        wanted = getattr(where, "audio_format", None)
    with_output_format = getattr(tts, "with_output_format", None)
    if (
        not isinstance(wanted, AudioFormat)
        or not callable(with_output_format)
        or not TTS_PROVIDERS.is_config_instance(tts)
    ):
        return tts
    return with_output_format(wanted)


def _vad(given: Any, stt_ends_turns: bool, env: Mapping[str, str], problems: list[Problem]) -> Any:
    """Listen for speech with the best installed VAD, unless one is named.

    Without a VAD nothing ends the caller's turns, except when the STT does. Then the
    call goes on, and the caller only loses the means to interrupt the bot.
    """
    if given is None:
        return VADConfig()
    if isinstance(given, VADConfig):
        replace(given)  # Raises if a value that was set after construction is invalid.
        return given
    return _with_key(VAD_PROVIDERS, "vad", given, env, problems, is_optional=stt_ends_turns)


def _noise_reduction(given: Any, env: Mapping[str, str], problems: list[Problem]) -> Any:
    """Reduce noise only on request. ``True`` picks the best installed reducer."""
    if given is None or given is False:
        return None
    if given is True:
        return NoiseReducerConfig()
    return _with_key(NOISE_REDUCERS, "noise_reduction", given, env, problems)


def _echo_cancellation(
    given: Any, where: Any, env: Mapping[str, str], problems: list[Problem]
) -> Any:
    """Cancel echo where the bot's own voice reaches the microphone.

    The transport knows: a laptop speaker does that, and a phone line does not.
    """
    if given is None:
        given = default_echo_cancellation_enabled(where)
    if isinstance(given, bool):
        return EchoCancellationConfig(enabled=given)
    return _with_key(ECHO_CANCELLERS, "echo_cancellation", given, env, problems)


# ── Who ends the caller's turn ───────────────────────────────────────


def _ends_turns_itself(stt: Any) -> bool:
    """Whether this STT provider reports the end of a turn on its own."""
    if isinstance(stt, str):
        name, _, model = (part.strip() for part in stt.partition("/"))
        capabilities = STT_PROVIDERS.capabilities_for(name.lower(), model=model or None)
    else:
        capabilities = STT_PROVIDERS.capabilities_for_config(stt)
    return "native_endpointing" in capabilities


def _smart_turn(given: Any, where: Any, stt: Any) -> SmartTurnConfig:
    """Judge from the audio whether a pause ends the turn.

    That is on by default for a local microphone, where nobody minds loading the
    model, and off when the STT ends turns itself. A server has to ask for it.
    """
    if given is None:
        given = isinstance(where, LocalTransportConfig) and not _ends_turns_itself(stt)
    if isinstance(given, bool):
        return SmartTurnConfig(enabled=given)
    if not isinstance(given, SmartTurnConfig):
        raise EasyConfigError("smart_turn must be a bool or SmartTurnConfig.")
    return given


def _turn_taking(
    given: TurnManagerConfig, smart_turn: SmartTurnConfig, problems: list[Problem]
) -> TurnManagerConfig:
    """Use the smart-turn threshold, unless ``turn_taking`` sets its own."""
    turn_taking = copy.copy(given)
    turn_taking.validate()
    if not smart_turn.enabled or not smart_turn.model_path:
        return turn_taking
    if turn_taking.endpoint_threshold is None:
        return replace(turn_taking, endpoint_threshold=smart_turn.threshold)
    if turn_taking.endpoint_threshold != smart_turn.threshold:
        problems.append(
            _settings_warning(
                "turn_taking",
                f"Both turn_taking.endpoint_threshold ({turn_taking.endpoint_threshold:.3f}) and "
                f"smart_turn.threshold ({smart_turn.threshold:.3f}) are set to different values; "
                "the manager-level endpoint_threshold wins and the provider threshold is "
                "ignored. Set only one to avoid confusion.",
            )
        )
    return turn_taking


def _stt_ends_turns(
    stt: Any,
    turn_taking: TurnManagerConfig,
    smart_turn: SmartTurnConfig,
    telephony: TelephonyConfig | None,
) -> bool:
    """Let an STT that can end turns do it, unless the bot's author chose another way.

    Only one side may end a turn, or the bot answers twice. Push-to-talk, smart turn
    and voicemail detection each need EasyCat's own turn-taking.
    """
    chose_another_way = (
        turn_taking.mode is TurnMode.PUSH_TO_TALK
        or smart_turn.enabled
        or (telephony is not None and telephony.enable_voicemail_detector)
    )
    return _ends_turns_itself(stt) and not chose_another_way


# ── Agent, telephony, and policies ───────────────────────────────────


def _agent(given: Any, model: str | None) -> Any:
    if isinstance(given, str) and model is None:
        url = urlparse(given)
        if url.scheme in ("http", "https") and url.netloc:
            raise EasyConfigError(
                "agent_model is required when agent is a URL string. "
                "Set agent_model to the model identifier the remote "
                "Responses API server should use."
            )
    return given


def _mcp_servers(given: Sequence[str] | None) -> tuple[str, ...]:
    if given is None:
        return ()
    if isinstance(given, (str, bytes)):
        raise EasyConfigError(
            f"Invalid mcp_servers={given!r}. Must be a list of URI strings, "
            "not a single string; wrap it in a list."
        )
    try:
        uris = tuple(given)
    except TypeError:
        raise EasyConfigError(
            f"Invalid mcp_servers={given!r}. Must be a list of URI strings."
        ) from None
    for uri in uris:
        if not isinstance(uri, str):
            raise EasyConfigError(f"Invalid MCP server URI: {uri!r}. Must be a string.")
        if not uri.startswith(MCP_SCHEMES):
            raise EasyConfigError(
                f"Invalid MCP server URI: {uri!r}. Must start with one of {', '.join(MCP_SCHEMES)}"
            )
    return uris


def _timeouts(given: Any) -> TimeoutConfig:
    if not isinstance(given, TimeoutConfig):
        raise EasyConfigError("timeouts must be a TimeoutConfig instance.")
    timeouts = copy.copy(given)
    timeouts.validate()
    return timeouts


def _on_agent_failure(given: Any) -> Any:
    if given is not None and not isinstance(given, str) and not callable(given):
        raise EasyConfigError("on_agent_failure must be text, a callable, or None")
    if isinstance(given, str) and not given.strip():
        raise EasyConfigError("on_agent_failure text must not be empty")
    return given


def _telephony(given: Any) -> TelephonyConfig | None:
    """Check the phone settings, and copy them so a later change cannot reach a live call."""
    if given is None:
        return None
    if not isinstance(given, TelephonyConfig):
        raise EasyConfigError("telephony must be a TelephonyConfig instance or None.")
    given.validate()
    telephony = copy.copy(given)
    telephony.dtmf_aggregator = copy.copy(given.dtmf_aggregator)
    telephony.voicemail_detector = copy.copy(given.voicemail_detector)
    if given.outbound is not None:
        telephony.outbound = outbound = copy.copy(given.outbound)
        outbound.voicemail_detection = copy.copy(outbound.voicemail_detection)
        outbound.retry_strategy = copy.copy(outbound.retry_strategy)
    return telephony


def _caller_id_exposure(given: Any) -> CallerIdExposure:
    try:
        return _validate_caller_id_exposure(given)
    except ValueError as error:
        raise EasyConfigError(str(error)) from error


def _debug(given: Any, env: Mapping[str, str]) -> DebugConfig:
    """Apply the environment variables that change what a session records."""
    debug = given if isinstance(given, DebugConfig) else DebugConfig(level=given)
    capture_aec = env.get("EASYCAT_CAPTURE_AEC_REFERENCE")
    return replace(
        debug,
        data_dir=debug.data_dir or env.get("EASYCAT_DATA_DIR") or None,
        emergency_export=debug.emergency_export or is_truthy(env.get("EASYCAT_EMERGENCY_EXPORT")),
        capture_aec_reference=(
            debug.capture_aec_reference if capture_aec is None else is_truthy(capture_aec)
        ),
    )


def _show_in_debugger(env: Mapping[str, str]) -> bool:
    """``EASYCAT_DEV`` asks for it, and so does whoever loaded the developer debugger."""
    return is_truthy(env.get("EASYCAT_DEV")) or "easycat.debugger.dev" in sys.modules


# ── What stops the bot here ──────────────────────────────────────────


def _missing_agent(agent: Any) -> Iterator[Problem]:
    if agent is None:
        yield Problem(
            "missing-agent",
            "agent",
            EasyConfigError(
                "agent is required for an audio session. Pass agent=... to EasyConfig."
            ),
        )


_TRANSPORT_EXTRAS: dict[type, tuple[str, str]] = {
    LocalTransportConfig: ("local", "sounddevice"),
    WebRTCTransportConfig: ("webrtc", "aiortc"),
    WebTransportTransportConfig: ("webtransport", "aioquic"),
}
_VAD_EXTRAS = {
    "silero": ("silero-vad", "onnxruntime"),
    "funasr": ("funasr-vad", "kaldi_native_fbank"),
    "ten": ("ten-vad", "ten_vad"),
}


def _missing_extras(bot: Resolved) -> Iterator[Problem]:
    """Report each extra that a chosen part needs and this machine lacks.

    It is a warning when the bot runs without the part.
    """

    def needs(setting: str, extra: str, module: str, *, is_optional: bool = False):
        if not is_installed(module):
            yield Problem("missing-extra", setting, EASYCAT_E202(extra=extra), is_optional)

    if type(bot.where) in _TRANSPORT_EXTRAS:
        yield from needs("where", *_TRANSPORT_EXTRAS[type(bot.where)])
    for setting, catalog in _CATALOGS.items():
        spec = catalog.spec_for(getattr(bot, setting))
        if spec is not None and spec.extra and spec.probe_module:
            yield from needs(setting, spec.extra, spec.probe_module)
    if isinstance(bot.vad, VADConfig):
        extra, module = _VAD_EXTRAS[_vad_backend(bot.vad)]
        yield from needs("vad", extra, module, is_optional=bot.stt_ends_turns)
    if isinstance(bot.noise_reduction, NoiseReducerConfig):
        passes_through = (
            bot.noise_reduction.backend == "auto"
            and bot.noise_reduction.fallback_policy == "passthrough"
        )
        yield from needs("noise_reduction", "rnnoise", "pyrnnoise", is_optional=passes_through)
    if isinstance(bot.echo_cancellation, EchoCancellationConfig) and bot.echo_cancellation.enabled:
        passes_through = bot.echo_cancellation.fallback_policy == "passthrough"
        yield from needs("echo_cancellation", "aec", "livekit", is_optional=passes_through)
    if bot.smart_turn.enabled and bot.smart_turn.model_path:
        yield from needs("smart_turn", "smart-turn", "onnxruntime")


def _vad_backend(vad: VADConfig) -> str:
    """Name the VAD that ``"auto"`` picks, or the one to install when it finds none."""
    if vad.backend != "auto":
        return vad.backend
    installed = (name for name, (_, module) in _VAD_EXTRAS.items() if is_installed(module))
    return next(installed, "silero")


def _unsafe_bind(where: Any) -> Iterator[Problem]:
    """Report a server that strangers can reach and that asks for no token."""
    host = getattr(where, "host", None)
    has_token = (
        normalize_auth_token(getattr(where, "auth_token", None)) is not None
        or getattr(where, "stream_token_validator", None) is not None
    )
    if (
        host is not None
        and not is_loopback_host(host)
        and not has_token
        and not getattr(where, "unsafe_allow_no_auth", False)
    ):
        yield Problem(
            "unsafe-bind",
            "where",
            EasyConfigError(
                f"{type(where).__name__} listens on {host!r}, which other machines can "
                "reach, and accepts callers without a token. Set a token, or listen on "
                "127.0.0.1."
            ),
        )


def _pre_roll_too_short(bot: Resolved) -> Iterator[Problem]:
    """Report settings that cut off the first sound of what the caller says."""
    if not isinstance(bot.vad, VADConfig) or bot.turn_taking.mode is not TurnMode.VAD:
        return
    required_ms = bot.vad.min_speech_duration_ms + _ONSET_MARGIN_MS
    if bot.turn_taking.pre_roll_ms < required_ms:
        yield _settings_warning(
            "turn_taking",
            f"turn_taking.pre_roll_ms={bot.turn_taking.pre_roll_ms} is shorter than "
            f"vad.min_speech_duration_ms={bot.vad.min_speech_duration_ms} plus the "
            f"{_ONSET_MARGIN_MS} ms onset margin; the start of the speech may be clipped. "
            f"Increase pre_roll_ms to at least {required_ms} or lower min_speech_duration_ms.",
        )


def unshareable_settings(bot: Description) -> list[str]:
    """Name each setting that keeps the state of one call, so two calls cannot share it.

    A name or a config is fine, because every call builds its own provider from it. So
    is an agent of a known framework, because EasyCat keeps its history outside it.
    """
    settings = []
    if not (bot.agent is None or isinstance(bot.agent, str) or is_reusable_agent_spec(bot.agent)):
        settings.append("agent")
    for setting, catalog in _CATALOGS.items():
        value = getattr(bot, setting)
        is_provider = not (
            value is None
            or isinstance(value, (str, *_OTHER_VALUES[setting]))
            or catalog.is_config_instance(value)
        )
        if is_provider:
            settings.append(setting)
    return settings


def _not_shareable(setting: str) -> Problem:
    return Problem(
        "not-shareable",
        setting,
        EasyConfigError(
            f"{setting} is an object that belongs to one call, so sessions cannot share it."
        ),
    )


def _settings_warning(setting: str, message: str) -> Problem:
    return Problem("settings", setting, EasyConfigError(message), is_warning=True)


# ── For the servers and the terminal ─────────────────────────────────


def serve_token(
    given: str | None,
    *,
    host: str,
    unsafe_allow_no_auth: bool,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the token a server asks its callers for, or ``None`` for an open server.

    It falls back to ``EASYCAT_SERVE_TOKEN``, and a blank token is no token. Only
    ``unsafe_allow_no_auth`` opens a server that other machines can reach.
    """
    env = os.environ if environ is None else environ
    token = normalize_auth_token(given) or normalize_auth_token(env.get(EASYCAT_SERVE_TOKEN_ENV))
    if token is None and not is_loopback_host(host) and not unsafe_allow_no_auth:
        raise EasyConfigError(
            f"Refusing to bind {host!r} without a token. Pass serve_token= "
            f"(or set {EASYCAT_SERVE_TOKEN_ENV}) when serving beyond loopback, or pass "
            "unsafe_allow_no_auth=True to bind an unauthenticated endpoint."
        )
    return token


_TRANSPORT_LABELS: dict[type, str] = {
    LocalTransportConfig: "local-mic",
    WebRTCTransportConfig: "browser",
    WebSocketTransportConfig: "websocket",
    WebTransportTransportConfig: "webtransport",
    TwilioTransportConfig: "phone",
    TelnyxTransportConfig: "phone",
}


def wired_summary(bot: Resolved) -> str:
    """Say in one line which parts a session is made of."""
    echo = bot.echo_cancellation
    cancels_echo = (
        echo.enabled if isinstance(echo, EchoCancellationConfig) else is_active_provider(echo)
    )
    transport = _TRANSPORT_LABELS.get(type(bot.where), type(bot.where).__name__)
    return (
        f"easycat: wired stt={_provider_label(STT_PROVIDERS, bot.stt)}, "
        f"tts={_provider_label(TTS_PROVIDERS, bot.tts)}, transport={transport}, "
        f"noise-reduction={'on' if is_active_provider(bot.noise_reduction) else 'off'}, "
        f"echo-cancel={'on' if cancels_echo else 'off'}"
    )


def _provider_label(catalog: ProviderCatalog, provider: Any) -> str:
    if isinstance(provider, str):
        return provider
    return catalog.name_for_config(provider) or type(provider).__name__
