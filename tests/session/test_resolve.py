"""Every choice a session leaves open, and what stops a bot on this machine."""

from __future__ import annotations

import functools
import logging
import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass, replace
from typing import Any

import pytest

from easycat.app import VoiceApp
from easycat.audio.echo_cancellation import EchoCancellationConfig, PassthroughAEC
from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K, AudioFormat
from easycat.audio.noise_reduction import NoiseReducerConfig, PassthroughNoiseReducer
from easycat.errors import EasyCatError, EasyConfigError
from easycat.session import _resolve
from easycat.session._resolve import (
    Problem,
    Resolved,
    describe,
    raise_problems,
    resolve,
    unshareable_settings,
)
from easycat.session._silent import NoopSTT, NoopTTS, NoopVAD
from easycat.session.actions import SessionActions
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnMode, TurnTakingConfig
from easycat.smart_turn import SmartTurnConfig
from easycat.stt.cartesia import CartesiaSTTConfig
from easycat.stt.deepgram import DeepgramSTTConfig
from easycat.stt.elevenlabs import ElevenLabsSTTConfig
from easycat.stt.openai_realtime import OpenAIRealtimeSTTConfig
from easycat.telephony.config import (
    OutboundCallConfig,
    TelephonyConfig,
    VoicemailDetectionConfig,
)
from easycat.telephony.retry import RetryStrategyConfig
from easycat.timeouts import TimeoutConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.telnyx import TelnyxTransportConfig
from easycat.transports.twilio import TwilioConnectionTransport, TwilioTransportConfig
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport_config import WebTransportTransportConfig
from easycat.tts.cartesia import CartesiaTTSConfig
from easycat.tts.deepgram import DeepgramTTSConfig
from easycat.tts.elevenlabs import ElevenLabsTTSConfig
from easycat.tts.openai import OpenAITTSConfig
from easycat.vad import VADConfig
from tests._fakes import FakeTransport

KEYS = {"OPENAI_API_KEY": "openai-key", "DEEPGRAM_API_KEY": "deepgram-key"}

MIC = LocalTransportConfig()
BROWSER = WebRTCTransportConfig()
SOCKET = WebSocketTransportConfig()
TWILIO = TwilioTransportConfig()
PLACES = ["text", MIC, BROWSER, SOCKET, WebTransportTransportConfig(), TWILIO]
PLACES.append(TelnyxTransportConfig())
PLACE_IDS = [place if place == "text" else type(place).__name__ for place in PLACES]


class _Agent:
    async def run(self, text: str) -> str:
        return text


def _bot(**settings: Any) -> VoiceApp:
    return VoiceApp(**{"agent": _Agent(), **settings})


def _found(resolved: Resolved, kind: str) -> dict[str, Problem]:
    return {problem.setting: problem for problem in resolved.problems if problem.kind == kind}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The optional modules this machine has, which a test may change."""
    modules: set[str] = set()
    monkeypatch.setattr(_resolve, "is_installed", modules.__contains__)
    return modules


# ── Deciding has no side effects ─────────────────────────────────────


@pytest.mark.parametrize("where", PLACES, ids=PLACE_IDS)
@pytest.mark.parametrize("stt", ["openai-realtime", "deepgram/flux", "cartesia"])
def test_an_empty_environment_gives_problems_and_no_error(where: Any, stt: str) -> None:
    resolved = resolve(_bot(stt=stt, tts="elevenlabs"), where, {})

    if where == "text":
        assert resolved.problems == ()
        return
    missing = _found(resolved, "missing-key")
    assert set(missing) == {"stt", "tts"}
    assert "ELEVENLABS_API_KEY" in str(missing["tts"])
    # The description is as complete as with the keys, and no key is made up.
    keys = {"OPENAI_API_KEY": "k", "DEEPGRAM_API_KEY": "k", "CARTESIA_API_KEY": "k"}
    with_keys = resolve(_bot(stt=stt, tts="elevenlabs"), where, keys | {"ELEVENLABS_API_KEY": "k"})
    assert describe(resolved) == describe(with_keys)
    assert (resolved.stt.api_key, resolved.tts.api_key) == ("", "")


def test_resolving_needs_no_optional_package_no_network_and_no_device() -> None:
    """A fresh interpreter, because this one has imported some of the packages."""
    script = """
        import sys

        optional = {
            "agents", "aiortc", "aioquic", "anthropic", "audioop", "kaldi_native_fbank",
            "langchain_core", "langgraph", "livekit", "onnxruntime", "openai", "pydantic_ai",
            "pyrnnoise", "sounddevice", "ten_vad", "twilio", "workflows",
        }
        sys.modules.update(dict.fromkeys(optional))  # Importing one of these now fails.

        def refuse_sockets(event, _args):
            if event.startswith("socket."):
                raise AssertionError(event)

        sys.addaudithook(refuse_sockets)

        from easycat.app import VoiceApp
        from easycat.session._build import TRANSPORT_CONFIGS
        from easycat.session._resolve import resolve

        loaded = set(sys.modules)
        bot = VoiceApp(
            object(), stt="deepgram/flux", vad="silero", noise_reduction=True,
            echo_cancellation=True, smart_turn=True,
        )
        for where in ["text", *(config() for config in TRANSPORT_CONFIGS)]:
            resolved = resolve(bot, where, {}, shared=True)
            missing = {p.setting for p in resolved.problems if p.kind == "missing-extra"}
            if where != "text":
                assert missing >= {"vad", "noise_reduction", "echo_cancellation", "smart_turn"}
        # The standard library loads parts of itself when they are first needed.
        new = {name.partition(".")[0] for name in set(sys.modules) - loaded}
        assert not new - sys.stdlib_module_names
    """

    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr


def _logging_state() -> list[tuple[str, int, bool, tuple[int, ...]]]:
    loggers = [logging.getLogger(), *map(logging.getLogger, ("easycat", "easycat.session"))]
    return [(log.name, log.level, log.propagate, tuple(map(id, log.handlers))) for log in loggers]


@pytest.mark.parametrize("where", PLACES, ids=PLACE_IDS)
def test_resolving_changes_neither_its_input_nor_the_process(where: Any) -> None:
    bot = _bot(
        stt=OpenAIRealtimeSTTConfig(),
        tts=OpenAITTSConfig(),
        vad=VADConfig(min_speech_duration_ms=400),
        noise_reduction=NoiseReducerConfig(),
        smart_turn=SmartTurnConfig(enabled=True, threshold=0.7),
        # Validating turn-taking settings turns this into a TurnMode.
        turn_taking=TurnTakingConfig(mode="push_to_talk"),
        telephony=TelephonyConfig(outbound=OutboundCallConfig(from_number="+15551234567")),
        mcp_servers=["https://tools.example"],
        debug="full",
    )
    environ = {**KEYS, "EASYCAT_DATA_DIR": "/data", "EASYCAT_EMERGENCY_EXPORT": "1"}
    before = (repr(bot), repr(where), dict(environ), dict(os.environ), _logging_state())

    resolve(bot, where, environ)

    assert (repr(bot), repr(where), environ, dict(os.environ), _logging_state()) == before
    assert not bot.stt.api_key


def test_only_the_given_environment_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENAI_API_KEY", "EASYCAT_DEV", "EASYCAT_EMERGENCY_EXPORT"):
        monkeypatch.setenv(name, "1")

    ignored = resolve(_bot(), SOCKET, {})
    used = resolve(_bot(), SOCKET)

    assert set(_found(ignored, "missing-key")) == {"stt", "tts"}
    assert ignored.debug.emergency_export is False
    assert _found(used, "missing-key") == {}
    assert used.debug.emergency_export is used.show_in_debugger is True


def test_resolving_constructs_no_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a provider was built")

    for catalog in _resolve._CATALOGS.values():
        specs = {name: replace(spec, provider_cls=explode) for name, spec in catalog.specs.items()}
        monkeypatch.setattr(catalog, "specs", specs)

    resolve(_bot(noise_reduction=True, echo_cancellation=True), MIC, KEYS)


# ── Keys ─────────────────────────────────────────────────────────────


def test_a_name_becomes_a_config_with_the_key_from_the_environment() -> None:
    resolved = resolve(_bot(stt="deepgram/nova-2"), SOCKET, KEYS)

    assert resolved.stt == DeepgramSTTConfig(api_key="deepgram-key", model="nova-2")
    assert resolved.tts.api_key == "openai-key"


def test_a_key_in_the_config_wins_over_the_environment() -> None:
    given = DeepgramSTTConfig(api_key="my-key")

    assert resolve(_bot(stt=given), SOCKET, KEYS).stt is given


@pytest.mark.parametrize("key", ["", "   "])
def test_a_blank_key_is_a_missing_key(key: str) -> None:
    resolved = resolve(_bot(), SOCKET, {"OPENAI_API_KEY": key})

    assert set(_found(resolved, "missing-key")) == {"stt", "tts"}


def test_an_unknown_provider_name_raises() -> None:
    with pytest.raises(EasyCatError, match="nobody"):
        resolve(_bot(stt="nobody"), SOCKET, KEYS)


def test_an_error_that_a_provider_explains_itself_is_not_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explained = EasyConfigError("choose a model that speaks French")

    def config_cls(**_options: object) -> DeepgramSTTConfig:
        raise explained

    specs = _resolve.STT_PROVIDERS.specs
    monkeypatch.setitem(specs, "deepgram", replace(specs["deepgram"], config_cls=config_cls))

    with pytest.raises(EasyConfigError) as raised:
        resolve(_bot(stt="deepgram"), SOCKET, KEYS)
    assert raised.value is explained


def test_providers_the_caller_built_pass_through() -> None:
    providers = {
        "stt": NoopSTT(),
        "tts": NoopTTS(),
        "vad": NoopVAD(),
        "noise_reduction": PassthroughNoiseReducer(),
        "echo_cancellation": PassthroughAEC(),
    }

    resolved = resolve(_bot(**providers), SOCKET, {})

    assert all(getattr(resolved, name) is given for name, given in providers.items())
    assert resolved.problems == ()


# ── What depends on the transport ────────────────────────────────────


@pytest.mark.parametrize(
    ("where", "cancels"),
    [(MIC, True), (BROWSER, True), (SOCKET, False), (TWILIO, False)],
    ids=["mic", "browser", "websocket", "phone"],
)
def test_the_transport_decides_about_echo(where: Any, cancels: bool) -> None:
    assert resolve(_bot(), where, KEYS).echo_cancellation == EchoCancellationConfig(
        enabled=cancels
    )
    for given in (True, False):
        chosen = resolve(_bot(echo_cancellation=given), where, KEYS).echo_cancellation
        assert chosen.enabled is given


class _SpeakerPhone(FakeTransport):
    default_echo_cancellation_enabled = True


def test_a_transport_of_your_own_can_ask_for_echo_cancellation() -> None:
    assert resolve(_bot(), _SpeakerPhone(), KEYS).echo_cancellation.enabled is True
    assert resolve(_bot(), FakeTransport(), KEYS).echo_cancellation.enabled is False


@pytest.mark.parametrize(
    ("where", "tts", "sample_rate", "output_format"),
    [
        (SOCKET, "openai", 24_000, PCM16_MONO_16K),
        (SOCKET, "deepgram", 16_000, PCM16_MONO_16K),
        (SOCKET, "cartesia", 16_000, PCM16_MONO_16K),
        (SOCKET, "elevenlabs", 16_000, PCM16_MONO_16K),
        (TWILIO, "openai", 24_000, PCM16_MONO_8K),
        (TWILIO, "deepgram", 8_000, PCM16_MONO_8K),
        (TWILIO, "cartesia", 8_000, PCM16_MONO_8K),
        # ElevenLabs has no 8 kHz PCM, so EasyCat resamples.
        (TWILIO, "elevenlabs", 16_000, PCM16_MONO_8K),
        (TwilioConnectionTransport(None), "deepgram", 8_000, PCM16_MONO_8K),
    ],
    ids=lambda value: (
        type(value).__name__ if hasattr(value, "preferred_tts_output_format") else None
    ),
)
def test_the_tts_speaks_the_format_the_transport_plays(
    where: Any, tts: str, sample_rate: int, output_format: AudioFormat
) -> None:
    resolved = resolve(_bot(tts=tts), where, {}).tts

    # OpenAI always answers with 24 kHz, so its config has no rate to choose.
    assert getattr(resolved, "sample_rate", 24_000) == sample_rate
    assert resolved.output_format == output_format


@pytest.mark.parametrize(
    "config_class", [OpenAITTSConfig, DeepgramTTSConfig, CartesiaTTSConfig, ElevenLabsTTSConfig]
)
def test_the_tts_keeps_a_format_its_author_chose(config_class: Any) -> None:
    chosen = config_class(output_format=PCM16_MONO_16K)

    assert resolve(_bot(tts=chosen), TWILIO, KEYS).tts.output_format == PCM16_MONO_16K


# ── Who ends the caller's turn ───────────────────────────────────────

FLUX = DeepgramSTTConfig(api_key="k", model="flux-general-en")


@pytest.mark.parametrize(
    ("where", "stt", "judges"),
    [
        (MIC, "openai-realtime", True),
        (MIC, FLUX, False),
        (SOCKET, "openai-realtime", False),
        (TWILIO, "openai-realtime", False),
    ],
    ids=["mic", "mic-with-native-turns", "websocket", "phone"],
)
def test_smart_turn_is_on_by_default_only_for_a_microphone(
    where: Any, stt: Any, judges: bool
) -> None:
    assert resolve(_bot(stt=stt), where, KEYS).smart_turn.enabled is judges


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({}, True),
        ({"stt": "openai-realtime"}, False),
        ({"smart_turn": True}, False),
        ({"turn_taking": TurnTakingConfig(mode=TurnMode.PUSH_TO_TALK)}, False),
        ({"telephony": TelephonyConfig(enable_voicemail_detector=True)}, False),
        ({"telephony": TelephonyConfig()}, True),
    ],
    ids=["native", "not-native", "smart-turn", "push-to-talk", "voicemail", "plain-phone"],
)
def test_an_stt_that_can_end_turns_does_so(settings: dict[str, Any], expected: bool) -> None:
    resolved = resolve(_bot(**{"stt": FLUX, **settings}), SOCKET, KEYS)

    assert resolved.stt_ends_turns is expected


@pytest.mark.parametrize(
    ("stt", "ends_turns"),
    [
        ("deepgram/flux", True),
        ("deepgram/nova-3", False),
        ("cartesia", True),
        ("cartesia/ink-2", True),
        ("cartesia/ink-whisper", False),
        # ink-2 speaks only English, so another language gets ink-whisper.
        (CartesiaSTTConfig(language="fr"), False),
        ("elevenlabs", True),
        (ElevenLabsSTTConfig(commit_strategy="manual"), False),
        ("openai", False),
    ],
)
def test_which_stt_models_end_turns(stt: Any, ends_turns: bool) -> None:
    assert resolve(_bot(stt=stt), MIC, {}).stt_ends_turns is ends_turns


def test_the_choice_does_not_wait_for_the_key() -> None:
    resolved = resolve(_bot(stt="deepgram/flux-general-en"), MIC, {})

    assert resolved.stt_ends_turns is True
    assert resolved.smart_turn.enabled is False


def test_smart_turn_must_be_a_switch_or_settings() -> None:
    with pytest.raises(EasyConfigError, match="smart_turn must be a bool or SmartTurnConfig"):
        resolve(_bot(smart_turn="yes"), SOCKET, KEYS)


def test_the_smart_turn_threshold_reaches_turn_taking_unless_that_sets_one() -> None:
    judge = SmartTurnConfig(enabled=True, threshold=0.7)
    own = TurnTakingConfig(endpoint_threshold=0.4)

    follows = resolve(_bot(smart_turn=judge), SOCKET, KEYS)
    differs = resolve(_bot(smart_turn=judge, turn_taking=own), SOCKET, KEYS)

    assert follows.turn_taking.endpoint_threshold == 0.7
    assert _found(follows, "settings") == {}
    assert differs.turn_taking.endpoint_threshold == 0.4
    assert "set to different values" in str(_found(differs, "settings")["turn_taking"])


# ── Copies ───────────────────────────────────────────────────────────


def test_a_later_change_does_not_reach_the_resolved_settings() -> None:
    retry = RetryStrategyConfig(max_retries=4)
    outbound = OutboundCallConfig(from_number="+15551234567", retry_strategy=retry)
    turn_taking, timeouts, servers = (
        TurnTakingConfig(),
        TimeoutConfig(),
        ["https://tools.example"],
    )
    resolved = resolve(
        _bot(
            telephony=TelephonyConfig(outbound=outbound),
            turn_taking=turn_taking,
            timeouts=timeouts,
            mcp_servers=servers,
        ),
        SOCKET,
        KEYS,
    )

    retry.max_retries = 1
    outbound.from_number = "+15550000000"
    turn_taking.pre_roll_ms = 1
    timeouts.agent_timeout = 1.0
    servers.clear()

    assert resolved.telephony.outbound.retry_strategy.max_retries == 4
    assert resolved.telephony.outbound.from_number == "+15551234567"
    assert resolved.turn_taking.pre_roll_ms == TurnTakingConfig().pre_roll_ms
    assert resolved.timeouts.agent_timeout == TimeoutConfig().agent_timeout
    assert resolved.mcp_servers == ("https://tools.example",)


def test_the_copies_keep_the_class_of_the_phone_settings() -> None:
    class Phone(TelephonyConfig):
        pass

    class Outbound(OutboundCallConfig):
        pass

    phone = Phone(outbound=Outbound(from_number="+15551234567"))

    telephony = resolve(_bot(telephony=phone), SOCKET, KEYS).telephony

    assert telephony is not phone
    assert (type(telephony), type(telephony.outbound)) == (Phone, Outbound)


# ── What a session records ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("configured", "environ", "expected"),
    [
        (None, {}, None),
        (None, {"EASYCAT_DATA_DIR": "/env"}, "/env"),
        ("/mine", {"EASYCAT_DATA_DIR": "/env"}, "/mine"),
    ],
)
def test_the_data_directory(configured: Any, environ: dict[str, str], expected: Any) -> None:
    resolved = resolve(_bot(debug=DebugConfig(data_dir=configured)), "text", environ)

    assert resolved.debug.data_dir == expected


@pytest.mark.parametrize(
    ("configured", "variable", "expected"),
    [(False, None, False), (True, None, True), (False, "1", True), (True, "0", False)],
)
def test_the_environment_wins_about_recording_the_echo_reference(
    configured: bool, variable: str | None, expected: bool
) -> None:
    environ = {} if variable is None else {"EASYCAT_CAPTURE_AEC_REFERENCE": variable}
    debug = DebugConfig(capture_aec_reference=configured)

    resolved = resolve(_bot(debug=debug), "text", environ)

    assert resolved.debug.capture_aec_reference is expected


def test_a_debug_level_is_short_for_debug_settings() -> None:
    assert resolve(_bot(debug="full"), "text", {}).debug == DebugConfig(level="full")
    with pytest.raises(EasyConfigError, match="Invalid debug='loud'"):
        resolve(_bot(debug="loud"), "text", {})


# ── Problems ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("where", ["text", SOCKET], ids=["text", "audio"])
def test_a_bot_needs_an_agent(where: Any) -> None:
    first, *_ = resolve(VoiceApp(None), where, {}).problems

    assert (first.kind, first.setting) == ("missing-agent", "agent")


def test_an_address_is_not_an_agent() -> None:
    problem = _found(resolve(_bot(agent="https://agent.example"), "text", {}), "settings")

    assert "RemoteResponsesAPIBridge(base_url=" in str(problem["agent"])


class _SyncAgent:
    def run(self, text: str) -> str:
        return text


class _TenantWorkflow:
    async def on_user_turn(self, text: str, tenant: str) -> str:
        return text


@pytest.mark.parametrize(
    ("agent", "message"),
    [
        (3, "int is not an agent. Pass an agent of"),
        (_SyncAgent(), "_SyncAgent.run must be async"),
        (_TenantWorkflow(), "2 required positional parameters"),
    ],
    ids=["int", "sync", "workflow"],
)
@pytest.mark.parametrize("shared", [False, True])
def test_an_object_that_cannot_answer_is_a_problem(agent: Any, message: str, shared: bool) -> None:
    problems = resolve(_bot(agent=agent), "text", {}, shared=shared).problems

    assert [(p.kind, p.setting) for p in problems] == [("settings", "agent")]
    assert message in str(problems[0])


def _make_agent(model: str) -> _Agent:
    raise AssertionError("resolving calls no factory")


async def _answer(text: str) -> str:
    return text


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"agent": _make_agent}, "and it is missing a required argument: 'model'"),
        ({"agent": _answer}, "put it in a class"),
        ({"stt": lambda model: NoopSTT()}, "called without arguments, once for each conversation"),
    ],
)
def test_a_factory_that_needs_arguments_is_a_problem(
    settings: dict[str, Any], message: str
) -> None:
    (setting,) = settings

    problem = _found(resolve(_bot(**settings), SOCKET, KEYS), "settings")[setting]

    assert message in str(problem)


@pytest.mark.parametrize(
    "agent", [_Agent, lambda: _make_agent("small"), functools.partial(_make_agent, "small")]
)
def test_a_factory_without_arguments_is_fine_and_is_not_called(agent: Any) -> None:
    assert _found(resolve(_bot(agent=agent), "text", {}), "settings") == {}


def test_one_problem_raises_its_own_error() -> None:
    with pytest.raises(EasyCatError, match="OPENAI_API_KEY") as raised:
        raise_problems(resolve(_bot(vad=NoopVAD()), SOCKET, {}).problems, "Not yet:")

    assert raised.value.code == "EASYCAT_E203"


def test_several_problems_are_listed_together(installed: set[str]) -> None:
    problems = resolve(_bot(smart_turn=True), SOCKET, {}).problems

    with pytest.raises(EasyConfigError) as raised:
        raise_problems(problems, "Not yet:")

    headline, *lines = raised.value.message.splitlines()
    assert headline == "Not yet:"
    assert "  - Missing API key: OPENAI_API_KEY" in lines
    # One command installs everything that is missing.
    assert "  - Missing extras: silero-vad, smart-turn" in lines
    assert "uv add 'easycat[silero-vad,smart-turn]'" in raised.value.message


@pytest.mark.parametrize(
    ("where", "extra", "module"),
    [
        (MIC, "local", "sounddevice"),
        (BROWSER, "browser", "aiortc"),
        (WebTransportTransportConfig(), "webtransport", "aioquic"),
    ],
    ids=["mic", "browser", "webtransport"],
)
def test_a_transport_reports_its_missing_extra(
    installed: set[str], where: Any, extra: str, module: str
) -> None:
    problem = _found(resolve(_bot(), where, KEYS), "missing-extra")["where"]
    assert (problem.error.code, problem.error.context) == ("EASYCAT_E202", {"extra": extra})
    assert problem.is_warning is False

    installed.add(module)
    assert "where" not in _found(resolve(_bot(), where, KEYS), "missing-extra")


def test_a_vad_is_needed_unless_the_stt_ends_the_turns(installed: set[str]) -> None:
    needed = _found(resolve(_bot(), SOCKET, KEYS), "missing-extra")["vad"]
    optional = _found(resolve(_bot(stt=FLUX), SOCKET, KEYS), "missing-extra")["vad"]
    assert (needed.is_warning, optional.is_warning) == (False, True)

    installed.add("ten_vad")
    assert "vad" not in _found(resolve(_bot(), SOCKET, KEYS), "missing-extra")
    named = resolve(_bot(vad=VADConfig(backend="silero")), SOCKET, KEYS)
    assert "vad" in _found(named, "missing-extra")


@pytest.mark.parametrize(
    ("setting", "forgiving", "strict"),
    [
        ("noise_reduction", True, NoiseReducerConfig(fallback_policy="error")),
        ("echo_cancellation", True, EchoCancellationConfig(enabled=True, fallback_policy="error")),
    ],
)
def test_a_part_with_a_fallback_only_warns(
    installed: set[str], setting: str, forgiving: Any, strict: Any
) -> None:
    for given, is_warning in ((forgiving, True), (strict, False)):
        problems = _found(resolve(_bot(**{setting: given}), SOCKET, KEYS), "missing-extra")
        assert problems[setting].is_warning is is_warning


def test_a_part_that_is_off_needs_nothing(installed: set[str]) -> None:
    resolved = resolve(
        _bot(noise_reduction=False, echo_cancellation=False, smart_turn=False), SOCKET, KEYS
    )

    assert set(_found(resolved, "missing-extra")) == {"vad"}


@dataclass
class _ServerConfig:
    host: str = "0.0.0.0"
    auth_token: str | None = None
    unsafe_allow_no_auth: bool = False


@pytest.mark.parametrize(
    ("where", "is_unsafe"),
    [
        (_ServerConfig(), True),
        (_ServerConfig(auth_token="  "), True),
        (_ServerConfig(auth_token="secret"), False),
        (_ServerConfig(host="127.0.0.1"), False),
        (_ServerConfig(unsafe_allow_no_auth=True), False),
        (WebSocketTransportConfig(host="0.0.0.0"), True),
        (MIC, False),
        ("text", False),
    ],
)
def test_a_public_server_without_a_token_is_a_problem(where: Any, is_unsafe: bool) -> None:
    assert ("where" in _found(resolve(_bot(), where, KEYS), "unsafe-bind")) is is_unsafe


def test_a_pre_roll_shorter_than_the_speech_onset_is_a_warning() -> None:
    short = TurnTakingConfig(pre_roll_ms=200)
    vad = VADConfig(min_speech_duration_ms=250)

    warning = _found(resolve(_bot(vad=vad, turn_taking=short), SOCKET, KEYS), "settings")
    assert warning["turn_taking"].is_warning is True
    assert "at least 400" in str(warning["turn_taking"])

    button = TurnTakingConfig(pre_roll_ms=200, mode=TurnMode.PUSH_TO_TALK)
    assert _found(resolve(_bot(vad=vad, turn_taking=button), SOCKET, KEYS), "settings") == {}
    assert _found(resolve(_bot(), SOCKET, KEYS), "settings") == {}


@pytest.mark.parametrize("telephony", [None, TelephonyConfig(enable_voicemail_detector=True)])
def test_the_pre_roll_matters_to_barge_in_too(telephony: Any) -> None:
    """The VAD still hears the caller interrupt when the STT ends the turns."""
    short = TurnTakingConfig(pre_roll_ms=0)
    bot = _bot(stt=FLUX, turn_taking=short, telephony=telephony)

    assert "turn_taking" in _found(resolve(bot, SOCKET, KEYS), "settings")


def test_objects_that_belong_to_one_call_cannot_be_shared() -> None:
    bot = _bot(stt=NoopSTT(), tts="openai", vad=VADConfig(), noise_reduction=True)

    assert unshareable_settings(bot) == ["agent", "stt"]
    # A class makes one for each call.
    assert unshareable_settings(_bot(agent=_Agent, stt=NoopSTT, session_actions=_Agent)) == []
    assert unshareable_settings(_bot(agent=_Agent, session_actions=SessionActions())) == [
        "session_actions"
    ]
    assert set(_found(resolve(bot, SOCKET, KEYS, shared=True), "not-shareable")) == {
        "agent",
        "stt",
    }
    assert _found(resolve(bot, SOCKET, KEYS), "not-shareable") == {}


@pytest.mark.parametrize(
    ("setting", "value"),
    [("agent", True), ("stt", True), ("vad", True), ("stt", VADConfig())],
)
def test_a_value_for_another_setting_is_not_shareable(setting: str, value: Any) -> None:
    assert unshareable_settings(_bot(**{"agent": None, setting: value})) == [setting]


def test_raise_first_skips_warnings_and_other_kinds() -> None:
    keyless = resolve(_bot(), SOCKET, {})

    keyless.raise_first("missing-agent", "settings")
    with pytest.raises(EasyCatError, match="OPENAI_API_KEY"):
        keyless.raise_first("missing-agent", "missing-key")

    short = _bot(turn_taking=TurnTakingConfig(pre_roll_ms=1))
    resolve(short, SOCKET, KEYS).raise_first("settings")


# ── Values that are wrong everywhere ─────────────────────────────────


def _changed_later(settings: Any, **changes: Any) -> Any:
    """Settings that were valid when they were made."""
    for name, value in changes.items():
        setattr(settings, name, value)
    return settings


def _phone(**changes: Any) -> dict[str, TelephonyConfig]:
    return {"telephony": _changed_later(TelephonyConfig(), **changes)}


def _outbound(**changes: Any) -> dict[str, TelephonyConfig]:
    outbound = _changed_later(OutboundCallConfig(from_number="+15551234567"), **changes)
    return _phone(outbound=outbound)


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"mcp_servers": "https://tools.example"}, "wrap it in a list"),
        ({"mcp_servers": b"https://tools.example"}, "wrap it in a list"),
        ({"mcp_servers": 42}, "Must be a list of URI strings"),
        ({"mcp_servers": [None]}, "Must be a string"),
        ({"mcp_servers": ["ftp://tools.example"]}, "Must start with one of"),
        ({"timeouts": 60}, "timeouts must be a TimeoutConfig"),
        ({"on_agent_failure": " "}, "must not be empty"),
        ({"on_agent_failure": 42}, "on_agent_failure must be text, a callable, or None"),
        ({"greeting": 3}, "greeting must be text"),
        ({"agent_runner": 30}, "agent_runner must be an AgentRunnerConfig"),
        ({"session_actions": "end_call"}, "session_actions must be a SessionActions"),
        ({"telephony": {}}, "telephony must be a TelephonyConfig"),
        (_phone(caller_id_exposure="everyone"), "caller_id_exposure"),
        (_phone(enable_dtmf_aggregator="false"), "enable_dtmf_aggregator must be a boolean"),
        (_phone(outbound=object()), "telephony.outbound must be an OutboundCallConfig"),
        (_outbound(max_call_duration_s=0), "max_call_duration_s must be positive"),
        (_outbound(classification_gate="false"), "classification_gate must be a boolean"),
        (
            _outbound(
                voicemail_detection=_changed_later(VoicemailDetectionConfig(), mode="detect_end")
            ),
            "voicemail_detection.mode",
        ),
        (
            _outbound(
                retry_strategy=_changed_later(RetryStrategyConfig(), base_delay_s=float("nan"))
            ),
            "retry_strategy.*base_delay_s",
        ),
    ],
)
@pytest.mark.parametrize("where", ["text", SOCKET], ids=["text", "audio"])
def test_a_wrong_value_raises(where: Any, settings: dict[str, Any], message: str) -> None:
    with pytest.raises(EasyConfigError, match=message):
        resolve(_bot(**settings), where, KEYS)


def test_a_timeout_that_was_changed_to_a_wrong_value_raises() -> None:
    timeouts = _changed_later(TimeoutConfig(), agent_timeout=0.0)

    with pytest.raises(ValueError, match="agent_timeout must be a finite positive number"):
        resolve(_bot(timeouts=timeouts), SOCKET, KEYS)


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"vad": False}, "vad cannot be of type bool. Pass the name of a provider"),
        ({"stt": 5}, "stt cannot be of type int"),
        ({"tts": VADConfig()}, "tts cannot be of type VADConfig"),
        ({"noise_reduction": 0.5}, "noise_reduction cannot be of type float"),
        ({"turn_taking": "vad"}, "turn_taking must be a TurnTakingConfig"),
    ],
)
def test_a_wrong_value_raises_where_there_is_audio(settings: Any, message: str) -> None:
    with pytest.raises(EasyConfigError, match=message):
        resolve(_bot(**settings), SOCKET, KEYS)


# ── What to tell the user ────────────────────────────────────────────


def test_the_description_names_every_part() -> None:
    assert describe(resolve(_bot(stt="deepgram/nova-2", vad="silero"), MIC, KEYS)) == {
        "agent": "_Agent",
        "stt": "deepgram/nova-2",
        "tts": "openai/gpt-4o-mini-tts at 24 kHz",
        "vad": "silero",
        "smart_turn": "on",
        "noise_reduction": "off",
        "echo_cancellation": "on",
        "debug": "light",
    }
    assert describe(resolve(_bot(), TWILIO, KEYS))["tts"] == "openai/gpt-4o-mini-tts at 8 kHz"
    assert describe(resolve(_bot(stt=NoopSTT()), BROWSER, KEYS))["stt"] == "NoopSTT"
    assert describe(resolve(_bot(), "text", {})) == {"agent": "_Agent", "debug": "light"}


def test_the_description_names_a_factory_by_its_call() -> None:
    parts = describe(resolve(_bot(agent=_Agent, stt=NoopSTT), BROWSER, KEYS))

    assert (parts["agent"], parts["stt"]) == ("_Agent()", "NoopSTT()")


def test_the_description_says_off_for_parts_that_do_nothing() -> None:
    bot = _bot(noise_reduction=PassthroughNoiseReducer(), echo_cancellation=PassthroughAEC())

    parts = describe(resolve(bot, MIC, KEYS))

    assert (parts["noise_reduction"], parts["echo_cancellation"]) == ("off", "off")
