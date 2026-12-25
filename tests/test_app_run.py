"""``VoiceApp.run()`` and ``serve()``: from the first word to the last one."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar

import pytest
import websockets

import easycat.transports.local as local_module
from easycat import Session, TurnMode, TurnTakingConfig, VoiceApp
from easycat._launch import runner, terminal
from easycat.errors import EasyConfigError
from easycat.events import TurnStarted
from easycat.providers import AudioChunk
from easycat.server import WebSocketServerConfig
from easycat.testing import silent_pcm16_chunk
from easycat.transports.local import LocalTransportConfig
from tests._fakes import FakeTransport
from tests._sessions import EchoAgent, make_app
from tests.server._running_server import wait_until


@pytest.fixture(autouse=True)
def _environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("EASYCAT_DEV", "EASYCAT_QUIET", "EASYCAT_SERVE_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for module in ("easycat.session._resolve", "easycat.telephony._voice_server"):
        monkeypatch.setattr(f"{module}.is_installed", lambda _name: True)


class Microphone(FakeTransport):
    """Stands in for ``LocalTransport``: somebody says one thing and leaves."""

    made: ClassVar[list[Microphone]] = []
    talks_forever: ClassVar[bool] = False

    def __init__(self, config: LocalTransportConfig | None = None) -> None:
        super().__init__([silent_pcm16_chunk()] * 3)
        self.config = config
        Microphone.made.append(self)

    @classmethod
    def is_open(cls) -> bool:
        return any(microphone.connected for microphone in cls.made)

    async def receive_audio(self) -> AsyncIterator[AudioChunk]:
        async for chunk in super().receive_audio():
            yield chunk
        if Microphone.talks_forever:
            await asyncio.Event().wait()


@pytest.fixture
def microphone(monkeypatch: pytest.MonkeyPatch) -> type[Microphone]:
    monkeypatch.setattr(local_module, "LocalTransport", Microphone)
    monkeypatch.setattr(Microphone, "made", [])
    monkeypatch.setattr(Microphone, "talks_forever", False)
    return Microphone


def _type(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Put ``text`` where a text chat reads from."""
    reading, writing = os.pipe()
    os.write(writing, text.encode())
    os.close(writing)
    monkeypatch.setattr(sys, "stdin", open(reading))  # noqa: SIM115 the test owns it


# ── A conversation on this machine ────────────────────────────────────


def test_run_returns_when_the_conversation_is_over(microphone: type[Microphone]) -> None:
    make_app().run(input_device=3)

    (mic,) = microphone.made
    assert mic.config == LocalTransportConfig(input_device=3)
    assert mic.connected
    assert mic.disconnected


async def test_stop_ends_a_conversation(microphone: type[Microphone]) -> None:
    microphone.talks_forever = True
    stop = asyncio.Event()
    serving = asyncio.create_task(make_app().serve(stop=stop))
    await wait_until(microphone.is_open)

    stop.set()
    await asyncio.wait_for(serving, timeout=5)

    assert microphone.made[0].disconnected


async def test_a_cancelled_serve_still_closes_the_microphone(
    microphone: type[Microphone],
) -> None:
    microphone.talks_forever = True
    serving = asyncio.create_task(make_app().serve())
    await wait_until(microphone.is_open)

    serving.cancel()
    with pytest.raises(asyncio.CancelledError):
        await serving

    assert microphone.made[0].disconnected


def test_a_text_chat_ends_with_the_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _type(monkeypatch, "hello\nhow are you?\n")

    make_app(greeting="Hi!").run("text")

    output = capsys.readouterr()
    assert output.out.splitlines() == ["Hi!", "You said hello", "You said how are you?"]
    assert "Chat with EchoAgent" in output.err


def test_an_empty_line_ends_a_text_chat(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _type(monkeypatch, "hello\n\nnobody reads this\n")

    make_app().run("text")

    assert capsys.readouterr().out.splitlines() == ["You said hello"]


class _FailsOnce:
    """An agent that cannot answer the first time."""

    def __init__(self) -> None:
        self.asked = 0

    async def run(self, text: str) -> str:
        self.asked += 1
        if self.asked == 1:
            raise RuntimeError("the API key is missing")
        return f"You said {text}"


def test_somebody_who_types_sees_why_an_answer_failed_and_can_go_on(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _type(monkeypatch, "hello\nhello again\n")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    make_app(agent=_FailsOnce).run("text")

    output = capsys.readouterr()
    assert "The bot could not answer. RuntimeError: the API key is missing" in output.err
    assert "bot: You said hello again" in output.out
    assert [record for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_a_failed_answer_ends_a_script(monkeypatch: pytest.MonkeyPatch) -> None:
    _type(monkeypatch, "hello\nhello again\n")

    with pytest.raises(RuntimeError, match="the API key is missing"):
        make_app(agent=_FailsOnce).run("text")


async def test_push_to_talk_listens_to_the_keyboard(
    microphone: type[Microphone], monkeypatch: pytest.MonkeyPatch
) -> None:
    from easycat.session import push_to_talk

    held: list[Session] = []

    async def fake_keyboard(session: Session, **_settings: Any) -> None:
        held.append(session)

    monkeypatch.setattr(push_to_talk, "run_stdin_push_to_talk", fake_keyboard)
    microphone.talks_forever = True

    await make_app(turn_taking=TurnTakingConfig(mode=TurnMode.PUSH_TO_TALK)).serve()

    assert len(held) == 1


# ── per_session ───────────────────────────────────────────────────────


async def test_per_session_can_change_the_app(microphone: type[Microphone]) -> None:
    seen: list[Any] = []

    class Named(EchoAgent):
        def __init__(self, name: str) -> None:
            seen.append(name)

    def per_session(app: VoiceApp, transport: Any) -> VoiceApp:
        seen.append(transport)
        return app.replace(agent=Named("Ann"))

    await make_app(None).serve(per_session=per_session)

    assert seen == [microphone.made[0], "Ann"]


async def test_per_session_can_make_the_session_and_be_async(
    microphone: type[Microphone],
) -> None:
    turns: list[Any] = []

    async def per_session(app: VoiceApp, transport: Any) -> Session:
        session = app.session(transport)
        session.on(TurnStarted, turns.append)
        return session

    await make_app().serve(per_session=per_session)

    assert len(turns) == 1


async def test_per_session_that_returns_nothing_is_explained(
    microphone: type[Microphone],
) -> None:
    with pytest.raises(TypeError, match=r"per_session returned 'NoneType'. Return app\.replace"):
        await make_app().serve(per_session=lambda app, transport: None)


async def test_a_text_chat_has_no_transport_to_give_per_session() -> None:
    with pytest.raises(EasyConfigError, match="a text chat has none"):
        await make_app().serve("text", per_session=lambda app, transport: app)


# ── A server ──────────────────────────────────────────────────────────


async def _answers(port: int) -> bool:
    """Whether the server on ``port`` says that it is alive."""
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except OSError:
        return False
    writer.write(b"GET /health/live HTTP/1.1\r\nHost: localhost\r\n\r\n")
    status = await reader.readline()
    writer.close()
    return b" 200 " in status


@contextlib.asynccontextmanager
async def _serving(
    app: VoiceApp, port: int, **settings: Any
) -> AsyncIterator[tuple[str, asyncio.Event, asyncio.Task[None]]]:
    stop = asyncio.Event()
    serving = asyncio.create_task(app.serve("websocket", port=port, stop=stop, **settings))
    url = f"ws://127.0.0.1:{port}"
    try:
        async with asyncio.timeout(5):
            while True:
                if serving.done():
                    await serving
                if await _answers(port):
                    break
                await asyncio.sleep(0.01)
        yield url, stop, serving
    finally:
        stop.set()
        await asyncio.wait_for(serving, timeout=5)


@pytest.mark.integration_socket
async def test_each_caller_of_a_server_gets_their_own_parts(
    unused_tcp_port_factory: Any,
) -> None:
    agents: list[Any] = []

    class CountingAgent(EchoAgent):
        def __init__(self) -> None:
            agents.append(self)

    async with (
        _serving(make_app(CountingAgent), unused_tcp_port_factory()) as (url, _, _),
        websockets.connect(url) as first,
        websockets.connect(url) as second,
    ):
        for caller in (first, second):
            assert json.loads(await asyncio.wait_for(caller.recv(), timeout=5))

    assert len(agents) == 2


@pytest.mark.integration_socket
async def test_a_stopping_server_lets_the_bot_finish_its_sentence(
    unused_tcp_port_factory: Any,
) -> None:
    finished_talking = asyncio.Event()
    stops: list[bool] = []

    def per_session(app: VoiceApp, transport: Any) -> Session:
        session = app.session(transport)
        stop_session = session.stop

        async def stop(*, force: bool = False) -> None:
            stops.append(force)
            await finished_talking.wait()
            await stop_session(force=force)

        session.stop = stop  # type: ignore[method-assign]
        return session

    port = unused_tcp_port_factory()
    async with (
        _serving(make_app(), port, per_session=per_session) as (url, stop, serving),
        websockets.connect(url) as caller,
    ):
        await asyncio.wait_for(caller.recv(), timeout=5)

        stop.set()
        await asyncio.wait({serving}, timeout=0.2)
        assert not serving.done()
        assert not await _answers(port)

        finished_talking.set()
        await asyncio.wait_for(serving, timeout=5)

    assert stops
    assert True not in stops  # Nobody was cut off.


@pytest.mark.integration_socket
async def test_a_port_that_is_taken_is_named(unused_tcp_port_factory: Any) -> None:
    port = unused_tcp_port_factory()
    async with _serving(make_app(), port):
        with pytest.raises(OSError, match=str(port)):
            await make_app().serve(WebSocketServerConfig(port=port))


# ── Before anything is opened ─────────────────────────────────────────


@pytest.mark.parametrize("where", ["local", "text", "browser", "websocket", "twilio"])
def test_run_raises_what_check_reports(where: Any, microphone: type[Microphone]) -> None:
    app = make_app(None)
    problems = app.check(where).problems

    with pytest.raises(EasyConfigError) as raised:
        app.run(where)

    for problem in problems:
        assert str(problem) in str(raised.value)
    assert microphone.made == []


async def test_run_inside_a_running_loop_points_to_serve() -> None:
    with pytest.raises(RuntimeError, match=r"Use `await app\.serve\(\.\.\.\)` here"):
        make_app().run("text")


# ── What it prints ────────────────────────────────────────────────────


def test_run_says_what_is_running(
    microphone: type[Microphone], capsys: pytest.CaptureFixture[str]
) -> None:
    make_app().run()

    assert "FakeSTT() -> EchoAgent() -> FakeTTS()" in capsys.readouterr().err


@pytest.mark.parametrize("quiet", ["feedback", "environment"])
def test_run_can_be_quiet(
    microphone: type[Microphone],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    quiet: str,
) -> None:
    if quiet == "environment":
        monkeypatch.setenv("EASYCAT_QUIET", "1")
        make_app().run()
    else:
        make_app().run(feedback="off")

    output = capsys.readouterr()
    assert (output.out, output.err) == ("", "")


async def test_serve_announces_nothing(
    microphone: type[Microphone], capsys: pytest.CaptureFixture[str]
) -> None:
    await make_app().serve()

    output = capsys.readouterr()
    assert (output.out, output.err) == ("", "")


async def test_feedback_prints_the_conversation(
    microphone: type[Microphone], capsys: pytest.CaptureFixture[str]
) -> None:
    await make_app().serve(feedback="on")

    assert "Listening" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("feedback", "at_a_terminal", "quiet", "expected"),
    [
        ("auto", True, "", True),
        ("auto", False, "", False),
        ("on", False, "", True),
        ("off", True, "", False),
        ("on", True, "1", False),
    ],
)
def test_who_sees_the_conversation(
    monkeypatch: pytest.MonkeyPatch,
    feedback: terminal.Feedback,
    at_a_terminal: bool,
    quiet: str,
    expected: bool,
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    monkeypatch.setenv("EASYCAT_QUIET", quiet)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: at_a_terminal)

    assert terminal.wants_transcript(feedback) is expected


async def test_an_unknown_feedback_is_an_error(microphone: type[Microphone]) -> None:
    with pytest.raises(ValueError, match="Unknown feedback mode"):
        await make_app().serve(feedback="loud")  # type: ignore[arg-type]


@pytest.mark.parametrize("dev", ["argument", "environment"])
async def test_dev_opens_the_debugger_and_keeps_a_full_record(
    microphone: type[Microphone], monkeypatch: pytest.MonkeyPatch, dev: str
) -> None:
    import easycat.debugger.dev as dev_module

    opened: list[bool] = []
    debug: list[Any] = []
    monkeypatch.setattr(
        dev_module, "maybe_launch_dev_registry_ui", lambda *, dev: opened.append(dev)
    )

    def per_session(app: VoiceApp, transport: Any) -> VoiceApp:
        debug.append(app.debug)
        return app.replace(debug="off")

    if dev == "environment":
        monkeypatch.setenv("EASYCAT_DEV", "1")
        await make_app().serve(per_session=per_session)
    else:
        await make_app().serve(per_session=per_session, dev=True)

    assert opened == [True]
    assert debug == ["full"]


@pytest.mark.parametrize(
    ("setting", "level"),
    [(None, logging.WARNING), ("Debug", logging.DEBUG), ("loud", logging.WARNING)],
)
def test_run_prints_the_logs_that_you_ask_for(
    microphone: type[Microphone],
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    level: int,
) -> None:
    monkeypatch.delenv("EASYCAT_LOG_LEVEL", raising=False)
    if setting:
        monkeypatch.setenv("EASYCAT_LOG_LEVEL", setting)

    make_app().run()

    assert logging.getLogger("easycat").level == level


def test_the_logging_of_the_program_is_kept(
    microphone: type[Microphone], monkeypatch: pytest.MonkeyPatch
) -> None:
    package = logging.getLogger("easycat")
    handlers = list(package.handlers)
    monkeypatch.setattr(logging.getLogger(), "handlers", [logging.StreamHandler(io.StringIO())])

    make_app().run()

    assert package.handlers == handlers


# ── Ctrl+C ────────────────────────────────────────────────────────────

_BOT = """
import asyncio, sys
from easycat import VoiceApp
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD

def never_stops_talking(app, transport):
    session = app.session(transport)
    stop = session.stop
    session.stop = lambda *, force=False: stop(force=True) if force else asyncio.sleep(60)
    return session

app = VoiceApp(ScriptedAgent, stt=ScriptedSTT, tts=ScriptedTTS, vad=ScriptedVAD)
app.run("websocket", per_session=never_stops_talking, port={port}, drain_timeout_s=60)
print("clean end")
"""


async def _bot_process(tmp_path: Path, port: int) -> subprocess.Popen[str]:
    script = tmp_path / "bot.py"
    script.write_text(textwrap.dedent(_BOT.format(port=port)))
    process = subprocess.Popen(  # noqa: ASYNC220 the test needs it to be a real process
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    async with asyncio.timeout(20):
        while True:
            assert process.poll() is None, process.communicate()
            if await _answers(port):
                return process
            await asyncio.sleep(0.05)


@pytest.mark.integration_socket
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
async def test_a_signal_ends_run_without_a_traceback(
    tmp_path: Path, unused_tcp_port_factory: Any, sig: signal.Signals
) -> None:
    process = await _bot_process(tmp_path, unused_tcp_port_factory())

    process.send_signal(sig)
    out, err = await asyncio.to_thread(process.communicate, timeout=20)

    assert process.returncode == 0, err
    assert out == "clean end\n"
    assert "Traceback" not in err


@pytest.mark.integration_socket
async def test_the_second_ctrl_c_does_not_wait_for_the_calls(
    tmp_path: Path, unused_tcp_port_factory: Any
) -> None:
    port = unused_tcp_port_factory()
    process = await _bot_process(tmp_path, port)
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}") as caller:
            await asyncio.wait_for(caller.recv(), timeout=10)

            process.send_signal(signal.SIGINT)
            await asyncio.sleep(0.5)
            assert process.poll() is None  # The bot is still talking.

            process.send_signal(signal.SIGINT)
            out, err = await asyncio.to_thread(process.communicate, timeout=20)
        assert out == "clean end\n"
        assert "Traceback" not in err
    finally:
        process.kill()
        process.wait()


def test_the_first_task_to_finish_cancels_the_others() -> None:
    cancelled = asyncio.Event()

    async def waits() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def fails() -> None:
        raise RuntimeError("the keyboard is gone")

    async def main() -> None:
        with pytest.raises(RuntimeError, match="the keyboard is gone"):
            await runner._first_of(waits(), fails())
        assert cancelled.is_set()

    asyncio.run(main())
