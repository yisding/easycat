"""Every choice a session leaves open, and what stops a bot on this machine."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass, replace
from typing import Any

import pytest

from easycat.audio.echo_cancellation import EchoCancellationConfig, PassthroughAEC
from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_16K
from easycat.audio.noise_reduction import NoiseReducerConfig, PassthroughNoiseReducer
from easycat.errors import EasyCatError, EasyConfigError
from easycat.session import _resolve
from easycat.session._resolve import (
    Description,
    Problem,
    Resolved,
    resolve,
    serve_token,
    unshareable_settings,
    wired_summary,
)
from easycat.session._silent import NoopSTT, NoopTTS, NoopVAD
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnMode, TurnTakingConfig
from easycat.smart_turn import SmartTurnConfig
from easycat.stt.deepgram import DeepgramSTTConfig
from easycat.stt.openai_realtime import OpenAIRealtimeSTTConfig
from easycat.telephony.config import OutboundCallConfig, TelephonyConfig
from easycat.telephony.retry import RetryStrategyConfig
from easycat.timeouts import TimeoutConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.telnyx import TelnyxTransportConfig
from easycat.transports.twilio import TwilioTransportConfig
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport_config import WebTransportTransportConfig
from easycat.tts.openai import OpenAITTSConfig
from easycat.vad import VADConfig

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


def _bot(**settings: Any) -> Description:
    return Description(**{"agent": _Agent(), **settings})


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
    # The names are still there for whoever shows the problems.
    assert (resolved.stt, resolved.tts) == (stt, "elevenlabs")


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

        from easycat.session._resolve import _TRANSPORT_LABELS, Description, resolve

        loaded = set(sys.modules)
        bot = Description(
            agent=object(), stt="deepgram/flux", vad="silero", noise_reduction=True,
            echo_cancellation=True, smart_turn=True,
        )
        for where in ["text", *(config() for config in _TRANSPORT_LABELS)]:
            resolved = resolve(bot, where, {}, shared=True)
            missing = {p.setting for p in resolved.problems if p.kind == "missing-extra"}
            if where != "text":
                assert missing >= {"vad", "noise_reduction", "echo_cancellation", "smart_turn"}
        assert set(sys.modules) == loaded, set(sys.modules) - loaded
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
    loggers = [logging.getLogger(), *map(logging.getLogger, ("easycat", "easycat.config"))]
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
    [(MIC, True), (BROWSER, False), (SOCKET, False), (TWILIO, False)],
    ids=["mic", "browser", "websocket", "phone"],
)
def test_the_transport_decides_about_echo(where: Any, cancels: bool) -> None:
    assert resolve(_bot(), where, KEYS).echo_cancellation == EchoCancellationConfig(
        enabled=cancels
    )
    for given in (True, False):
        chosen = resolve(_bot(echo_cancellation=given), where, KEYS).echo_cancellation
        assert chosen.enabled is given


def test_the_tts_speaks_the_format_the_transport_plays() -> None:
    assert resolve(_bot(), TWILIO, KEYS).tts.output_format == PCM16_MONO_8K
    assert resolve(_bot(), SOCKET, KEYS).tts.output_format == PCM16_MONO_16K

    left_alone = resolve(_bot(align_tts_to_transport=False), TWILIO, KEYS).tts
    assert left_alone.output_format == OpenAITTSConfig().output_format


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


def test_an_audio_session_needs_an_agent_and_a_text_session_does_not() -> None:
    first, *_ = resolve(Description(), SOCKET, {}).problems

    assert (first.kind, first.setting) == ("missing-agent", "agent")
    assert resolve(Description(), "text", {}).problems == ()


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


def test_objects_that_belong_to_one_call_cannot_be_shared() -> None:
    bot = _bot(stt=NoopSTT(), tts="openai", vad=VADConfig(), noise_reduction=True)

    assert unshareable_settings(bot) == ["agent", "stt"]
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
    assert unshareable_settings(Description(**{setting: value})) == [setting]


def test_raise_first_skips_warnings_and_other_kinds() -> None:
    keyless = resolve(_bot(), SOCKET, {})

    keyless.raise_first("missing-agent", "settings")
    with pytest.raises(EasyCatError, match="OPENAI_API_KEY"):
        keyless.raise_first("missing-agent", "missing-key")

    short = _bot(turn_taking=TurnTakingConfig(pre_roll_ms=1))
    resolve(short, SOCKET, KEYS).raise_first("settings")


# ── Values that are wrong everywhere ─────────────────────────────────


def _changed_later(**settings: Any) -> TelephonyConfig:
    """Phone settings that were valid when they were made."""
    telephony = TelephonyConfig()
    for name, value in settings.items():
        setattr(telephony, name, value)
    return telephony


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"agent": "https://agent.example"}, "agent_model is required"),
        ({"mcp_servers": "https://tools.example"}, "wrap it in a list"),
        ({"mcp_servers": ["ftp://tools.example"]}, "Must start with one of"),
        ({"timeouts": 60}, "timeouts must be a TimeoutConfig"),
        ({"telephony": {}}, "telephony must be a TelephonyConfig"),
        ({"on_agent_failure": " "}, "must not be empty"),
        ({"telephony": _changed_later(caller_id_exposure="everyone")}, "caller_id_exposure"),
    ],
)
@pytest.mark.parametrize("where", ["text", SOCKET], ids=["text", "audio"])
def test_a_wrong_value_raises(where: Any, settings: dict[str, Any], message: str) -> None:
    with pytest.raises(EasyConfigError, match=message):
        resolve(_bot(**settings), where, KEYS)


# ── For the servers and the terminal ─────────────────────────────────


@pytest.mark.parametrize(
    ("given", "environ", "expected"),
    [
        ("mine", {"EASYCAT_SERVE_TOKEN": "env"}, "mine"),
        (None, {"EASYCAT_SERVE_TOKEN": "env"}, "env"),
        ("  ", {"EASYCAT_SERVE_TOKEN": "env"}, "env"),
        (None, {"EASYCAT_SERVE_TOKEN": "  "}, None),
        (None, {}, None),
    ],
)
def test_the_serve_token(given: str | None, environ: dict[str, str], expected: str | None) -> None:
    def token(host: str, *, is_open: bool = False) -> str | None:
        return serve_token(given, host=host, unsafe_allow_no_auth=is_open, environ=environ)

    assert token("127.0.0.1") == token("0.0.0.0", is_open=True) == expected
    if expected is not None:
        assert token("0.0.0.0") == expected
        return
    with pytest.raises(ValueError, match="Refusing to bind '0.0.0.0' without a token"):
        token("0.0.0.0")


def test_the_wired_summary_names_every_part() -> None:
    assert wired_summary(resolve(_bot(stt="deepgram/nova-2"), MIC, KEYS)) == (
        "easycat: wired stt=deepgram, tts=openai, transport=local-mic, "
        "noise-reduction=off, echo-cancel=on"
    )
    assert "stt=NoopSTT" in wired_summary(resolve(_bot(stt=NoopSTT()), BROWSER, KEYS))


def test_the_wired_summary_says_off_for_parts_that_do_nothing() -> None:
    bot = _bot(noise_reduction=PassthroughNoiseReducer(), echo_cancellation=PassthroughAEC())

    summary = wired_summary(resolve(bot, MIC, KEYS))

    assert summary.endswith("noise-reduction=off, echo-cancel=off")
