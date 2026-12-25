"""``VoiceApp``: describing a bot, checking it, and making conversations from it.

``tests/test_app_run.py`` covers ``run()`` and ``serve()``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from easycat import EasyCatError, SessionActions, TelephonyConfig, TimeoutConfig, VoiceApp
from easycat.agents import RemoteResponsesAPIBridge
from easycat.app import AppCheck
from easycat.errors import EasyConfigError
from easycat.events import AgentFinal, BotStoppedSpeaking
from easycat.server import BrowserServerConfig, WebSocketServerConfig
from easycat.server.config import ServerConfig
from easycat.stt import DeepgramSTTConfig
from easycat.telephony import DTMFAggregator
from easycat.testing import extract_transcript, load_bundle, scripted_session
from easycat.timeouts import AgentTimeoutError
from easycat.transports.local import LocalTransportConfig
from easycat.transports.twilio import TwilioTransportConfig
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.tts import OpenAITTSConfig
from tests._fakes import FakeSTT, FakeTransport, FakeTTS, FakeVAD
from tests._sessions import EchoAgent, make_app, make_session, make_text_session
from tests.server._running_server import wait_until


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from a machine with every extra installed and no key or setting."""
    for name in (
        "OPENAI_API_KEY",
        "EASYCAT_SERVE_TOKEN",
        "TWILIO_STREAM_URL",
        "TWILIO_AUTH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    _install(monkeypatch, lambda _module: True)


def _install(monkeypatch: pytest.MonkeyPatch, is_installed: Any) -> None:
    for module in ("easycat.session._resolve", "easycat.telephony._voice_server"):
        monkeypatch.setattr(f"{module}.is_installed", is_installed)


def _kinds(check: AppCheck) -> set[str]:
    return {problem.kind for problem in check.problems}


# ── The description ───────────────────────────────────────────────────


def test_an_app_needs_nothing_but_an_agent() -> None:
    """Making one reads no key, so that it can be a module-level name in a test."""
    assert VoiceApp(EchoAgent).stt == "openai-realtime"


def test_a_misspelled_setting_is_an_error() -> None:
    with pytest.raises(TypeError, match="sttt"):
        VoiceApp(EchoAgent, sttt="deepgram")  # type: ignore[call-arg]


def test_an_app_cannot_change_and_replace_makes_a_changed_copy() -> None:
    app = make_app(greeting="Hi!")

    with pytest.raises(dataclasses.FrozenInstanceError):
        app.greeting = "Hello!"  # type: ignore[misc]

    changed = app.replace(greeting="Hello!")
    assert (app.greeting, changed.greeting) == ("Hi!", "Hello!")
    assert changed.agent is app.agent
    with pytest.raises(TypeError, match="greetin"):
        app.replace(greetin="Hello!")


def test_keys_stay_out_of_everything_an_app_prints() -> None:
    app = VoiceApp(
        EchoAgent,
        stt=DeepgramSTTConfig(api_key="stt-secret"),
        tts=OpenAITTSConfig(api_key="tts-secret"),
    )
    place = BrowserServerConfig(serve_token="serve-secret")

    printed = f"{app!r} {app.check(place)} {app.check(place)!r}"

    assert "secret" not in printed


def test_an_app_loads_no_sdk() -> None:
    """``import easycat`` and a description stay fast, whichever extras are installed."""
    code = (
        "import sys\n"
        "from easycat import VoiceApp\n"
        "VoiceApp(object)\n"
        "print(sorted({'aiortc', 'agents', 'aiohttp', 'numpy', 'openai'} & set(sys.modules)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )

    assert result.stdout.strip() == "[]", result.stderr


# ── Where it runs ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "where", ["local", "text", "browser", "websocket", "webtransport", "twilio", "telnyx"]
)
def test_every_word_can_be_checked(where: Any) -> None:
    check = make_app().check(where)

    assert check.where == where
    assert check.parts["agent"] == "EchoAgent()"  # Each conversation gets its own.


@pytest.mark.parametrize(
    ("where", "word"),
    [
        (LocalTransportConfig(), "local"),
        (BrowserServerConfig(), "browser"),
        (WebSocketServerConfig(), "websocket"),
    ],
)
def test_a_settings_object_stands_for_its_word(where: Any, word: str) -> None:
    check = make_app().check(where)

    assert check.ok
    assert check.where == word


def test_an_unknown_place_suggests_the_nearest_word() -> None:
    with pytest.raises(EasyConfigError, match="Did you mean 'browser'") as raised:
        make_app().check("browsr")  # type: ignore[arg-type]

    assert "'twilio'" in str(raised.value)


@pytest.mark.parametrize(
    ("where", "option", "hint"),
    [
        ("browser", "prot", "Did you mean 'port'?"),
        ("websocket", "serve_tokn", "Did you mean 'serve_token'?"),
        ("local", "input_devise", "Did you mean 'input_device'?"),
        ("text", "port", "It takes no options."),
    ],
)
def test_an_unknown_option_suggests_the_right_one(where: Any, option: str, hint: str) -> None:
    with pytest.raises(EasyConfigError) as raised:
        make_app().check(where, **{option: 1})

    assert f"{where!r} has no option {option}=" in str(raised.value)
    assert hint in str(raised.value)


def test_options_do_not_go_with_a_settings_object() -> None:
    with pytest.raises(EasyConfigError, match="Put port= into the BrowserServerConfig"):
        make_app().check(BrowserServerConfig(), port=9000)


# ── check() ───────────────────────────────────────────────────────────


def test_check_names_the_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    app = VoiceApp(EchoAgent)

    check = app.check()

    assert not check.ok
    assert _kinds(check) == {"missing-key"}
    assert "OPENAI_API_KEY" in str(check)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    assert app.check().ok


def test_check_names_every_missing_extra_in_one_command(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, lambda _module: False)

    check = make_app(vad="silero").check("browser")

    assert _kinds(check) == {"missing-extra"}
    assert "uv add 'easycat[browser,silero-vad]'" in str(check)


@pytest.mark.parametrize("token", [None, "   "])
def test_check_refuses_a_public_server_without_a_token(token: str | None) -> None:
    check = make_app().check("browser", host="0.0.0.0", serve_token=token)

    assert _kinds(check) == {"unsafe-bind"}


def test_check_refuses_a_live_provider_that_callers_would_share() -> None:
    check = make_app(stt=FakeSTT()).check("browser")

    (problem,) = check.problems
    assert (problem.kind, problem.setting) == ("not-shareable", "stt")
    assert "Pass the class (stt=FakeSTT)" in str(problem)
    # One conversation has nobody to share it with.
    assert make_app(stt=FakeSTT()).check("local").ok


def test_check_refuses_a_live_agent_that_callers_would_share() -> None:
    bridge = RemoteResponsesAPIBridge(base_url="https://example.com", model="m")

    (problem,) = make_app(bridge).check("browser").problems

    assert (problem.kind, problem.setting) == ("not-shareable", "agent")


def test_what_per_session_provides_is_not_a_problem_of_the_app() -> None:
    app = make_app(None, stt=FakeSTT())

    assert _kinds(app.check("browser")) == {"missing-agent", "not-shareable"}
    assert app.check("browser", per_session=lambda app, transport: app).ok


def test_check_never_calls_a_factory() -> None:
    def opens_something() -> None:
        raise AssertionError("check() must not open anything")

    assert make_app(opens_something, stt=opens_something).check("browser").ok


def test_a_setting_that_is_wrong_everywhere_is_a_problem_and_no_crash() -> None:
    check = make_app(stt="nope").check()

    assert not check.ok
    assert "nope" in str(check)


def test_check_reads_as_a_report() -> None:
    lines = str(make_app(stt="nope-provider").check()).splitlines()
    assert lines[0] == "local: not ready"

    lines = str(make_app().check("text")).splitlines()
    assert lines[0] == "text: ready"
    assert any(line.split() == ["agent", "EchoAgent()"] for line in lines)


def test_check_names_a_part_that_you_wrote() -> None:
    class QuietRoom:
        async def process(self, chunk: Any) -> Any:
            return chunk

        def feed_reference(self, chunk: Any) -> None:
            pass

    check = make_app(echo_cancellation=QuietRoom()).check()

    assert "QuietRoom" in check.parts["echo_cancellation"]


def test_raise_for_problems_raises_what_check_found() -> None:
    make_app().check().raise_for_problems()

    with pytest.raises(EasyCatError, match="OPENAI_API_KEY"):
        VoiceApp(EchoAgent).check().raise_for_problems()


# ── session() ─────────────────────────────────────────────────────────


async def test_a_text_session_answers_without_audio() -> None:
    async with make_app().session("text") as chat:
        assert await chat.send_text("hello") == "You said hello"


async def test_a_conversation_can_be_exported_after_it_has_ended(tmp_path: Path) -> None:
    async with scripted_session(EchoAgent(), transcript="hello world") as call:
        spoken = asyncio.Event()
        call.on(BotStoppedSpeaking, lambda _event: spoken.set())
        await asyncio.wait_for(spoken.wait(), timeout=5)

    call.export_debug_bundle(str(tmp_path / "call.zip"))

    bundle = load_bundle(tmp_path / "call.zip")
    assert extract_transcript(bundle) == "User: hello world\nBot: You said hello world"


async def test_a_session_talks_through_the_transport_it_is_given() -> None:
    transport = FakeTransport()

    async with make_session(transport, greeting="Hi!") as session:
        await session.wait_ended()

    assert transport.connected
    assert transport.disconnected


@pytest.mark.parametrize("where", ["browser", "twilio", BrowserServerConfig()])
def test_a_server_is_not_one_conversation(where: Any) -> None:
    with pytest.raises(EasyConfigError, match=r"Use app\.run\('(browser|twilio)'\)"):
        make_app().session(where)


def test_a_server_of_your_own_is_not_a_place_to_run() -> None:
    class CarrierPigeonConfig(ServerConfig):
        problems = transport_config = ready_message = None  # type: ignore[assignment]

    with pytest.raises(EasyConfigError, match="There is no place .*CarrierPigeonConfig"):
        make_app().check(CarrierPigeonConfig())


def test_something_that_is_no_transport_is_refused() -> None:
    with pytest.raises(EasyConfigError, match="There is no place 5"):
        make_app().session(5)


def test_the_session_id_can_be_chosen_and_is_checked() -> None:
    session = make_app().session("text", session_id="call-42")
    assert session.session_id == "call-42"

    with pytest.raises(EasyConfigError):
        make_app().session("text", session_id="../escape")


@pytest.mark.parametrize("where", [WebSocketTransportConfig(), TwilioTransportConfig()])
def test_a_transport_config_is_a_connection_too(where: Any) -> None:
    assert make_app().session(where) is not None


def test_a_session_that_cannot_run_says_why() -> None:
    with pytest.raises(EasyCatError, match="OPENAI_API_KEY"):
        VoiceApp(EchoAgent).session(FakeTransport())
    with pytest.raises(EasyConfigError, match="A bot needs an agent"):
        make_text_session(None)


# ── Settings that reach the session ───────────────────────────────────


async def test_the_greeting_is_spoken() -> None:
    spoken: list[str] = []

    class RecordingTTS(FakeTTS):
        def __init__(self) -> None:
            super().__init__()
            self.synthesized_texts = spoken

    class Listening(FakeTransport):
        async def receive_audio(self) -> Any:
            await asyncio.sleep(10)
            yield  # pragma: no cover

    async with make_session(Listening(), tts=RecordingTTS, greeting="Hi there!"):
        await wait_until(lambda: bool(spoken))

    assert spoken == ["Hi there!"]


async def test_the_timeouts_are_kept() -> None:
    class Stuck:
        async def run(self, text: str) -> str:
            await asyncio.sleep(10)
            return text

    async with make_text_session(Stuck, timeouts=TimeoutConfig(agent_timeout=0.01)) as chat:
        with pytest.raises(AgentTimeoutError):
            await chat.send_text("hello")


def test_the_telephony_features_are_connected() -> None:
    session = make_session(telephony=TelephonyConfig(enable_dtmf_aggregator=True))

    (aggregator,) = session.telephony.helpers
    assert isinstance(aggregator, DTMFAggregator)


# ── One of its own for each conversation ──────────────────────────────


@pytest.mark.parametrize("is_function", [False, True], ids=["class", "function"])
def test_a_factory_is_called_once_for_each_conversation(is_function: bool) -> None:
    made: list[Any] = []

    class CountingAgent(EchoAgent):
        def __init__(self) -> None:
            made.append(self)

    app = make_app((lambda: CountingAgent()) if is_function else CountingAgent)
    assert made == []

    app.session("text")
    app.session("text")

    assert len(made) == 2
    assert made[0] is not made[1]


def test_every_part_can_be_made_by_a_factory() -> None:
    made: list[str] = []

    def make(name: str, part: Any) -> Any:
        return lambda: made.append(name) or part()

    app = VoiceApp(
        make("agent", EchoAgent),
        stt=make("stt", FakeSTT),
        tts=make("tts", FakeTTS),
        vad=make("vad", FakeVAD),
        session_actions=make("session_actions", SessionActions),
    )
    app.session(FakeTransport())

    assert sorted(made) == ["agent", "session_actions", "stt", "tts", "vad"]


def test_a_factory_that_fails_keeps_its_error_and_says_where() -> None:
    def broken() -> None:
        raise RuntimeError("no database")

    with pytest.raises(RuntimeError, match="no database") as raised:
        make_app(broken).session("text")

    assert raised.value.__notes__ == [
        "This happened while VoiceApp called agent= for a new conversation."
    ]


def test_a_factory_that_wants_arguments_is_explained() -> None:
    class NeedsCustomer(EchoAgent):
        def __init__(self, customer: str) -> None: ...

    app = make_app(NeedsCustomer)

    assert "NeedsCustomer" in str(app.check("text").problems[0])
    with pytest.raises(EasyConfigError, match="NeedsCustomer"):
        app.session("text")


async def test_conversations_at_the_same_time_share_nothing() -> None:
    class RemembersTheCaller:
        def __init__(self) -> None:
            self.heard: list[str] = []

        async def run(self, text: str) -> str:
            self.heard.append(text)
            await asyncio.sleep(0)
            return ", ".join(self.heard)

    app = make_app(RemembersTheCaller)
    answers: dict[str, list[str]] = {"ann": [], "bob": []}

    async def talk(name: str) -> None:
        async with app.session("text") as chat:
            chat.on(AgentFinal, lambda event: answers[name].append(event.text))
            for number in (1, 2):
                await chat.send_text(f"{name} {number}")

    await asyncio.gather(talk("ann"), talk("bob"))

    assert answers == {"ann": ["ann 1", "ann 1, ann 2"], "bob": ["bob 1", "bob 1, bob 2"]}
