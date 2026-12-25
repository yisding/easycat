"""``VoiceApp``: describe a voice bot once, and run it anywhere.

::

    from agents import Agent
    from easycat import VoiceApp

    agent = Agent(name="Support", instructions="Answer in one or two short sentences.")
    app = VoiceApp(agent, greeting="Hi! How can I help?")

    app.run()               # talk to it through your microphone
    app.run("text")         # type to it in the terminal
    app.run("browser")      # talk to it from a web page
    app.run("twilio")       # answer a phone number

An app is only a description. Making one needs no API key and no network, and it can
serve any number of callers at the same time. Each of them gets a
:class:`~easycat.session.Session`, which is one live conversation.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from easycat.agents.runner import AgentRunnerConfig
from easycat.audio.echo_cancellation import EchoCancellationConfig
from easycat.audio.noise_reduction import NoiseReducerConfig
from easycat.providers import (
    EchoCanceller,
    NoiseReducer,
    ProviderConfig,
    STTProvider,
    Transport,
    TTSProvider,
    VADProvider,
)
from easycat.session._resolve import Problem, problem_lines, raise_problems
from easycat.session.actions import SessionActionExecutor, SessionActions
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnTakingConfig
from easycat.smart_turn import SmartTurnConfig
from easycat.telephony.config import TelephonyConfig
from easycat.text.processors import LLMOutputProcessor
from easycat.timeouts import TimeoutConfig
from easycat.vad.factory import VADConfig

if TYPE_CHECKING:
    import asyncio

    from easycat.server.config import ServerConfig
    from easycat.session import Session
    from easycat.transports.local import LocalTransportConfig

__all__ = ["AppCheck", "VoiceApp"]

Word = Literal["local", "text", "browser", "websocket", "webtransport", "twilio", "telnyx"]

#: Changes the bot for one caller, or makes their session, given the app and the
#: caller's transport. It may be ``async``.
PerSession = Callable[["VoiceApp", Any], "VoiceApp | Session | Awaitable[VoiceApp | Session]"]


@dataclass(frozen=True, eq=False)
class VoiceApp:
    """A description of a voice bot: an agent, how it hears and speaks, and how it behaves.

    Only ``agent`` is required. ``stt``, ``tts`` and the other parts take a name such as
    ``"deepgram/nova-3"``, a config object when you want to choose more than the model, or
    a provider that you built yourself. To give each conversation its own, pass a class or
    a function without arguments that makes one. ``agent`` and ``session_actions`` take a
    class or such a function too.
    """

    #: An agent of the OpenAI Agents SDK, PydanticAI, LangChain, LangGraph or LlamaIndex,
    #: a bridge from ``easycat.agents``, or an object with ``async def run(self, text)``.
    agent: Any
    _: KW_ONLY

    # ── Hearing and speaking ─────────────────────────────────────────

    stt: str | ProviderConfig | STTProvider | Callable[[], Any] = "openai-realtime"
    tts: str | ProviderConfig | TTSProvider | Callable[[], Any] = "openai"
    #: Notices when the caller speaks, to end their turn and to let them interrupt.
    vad: str | ProviderConfig | VADProvider | Callable[[], Any] = field(default_factory=VADConfig)
    noise_reduction: bool | str | NoiseReducerConfig | NoiseReducer | Callable[[], Any] = False
    #: ``None`` cancels echo where the microphone can hear the bot: on a laptop and in a
    #: browser, and not on a phone.
    echo_cancellation: (
        bool | str | EchoCancellationConfig | EchoCanceller | Callable[[], Any] | None
    ) = None

    # ── The conversation ─────────────────────────────────────────────

    #: What the bot says first. Without it, the bot waits for the caller to speak.
    greeting: str | None = None
    turn_taking: TurnTakingConfig = field(default_factory=TurnTakingConfig)
    #: Tell from the caller's voice whether a pause ends their turn. ``None`` does that on
    #: a local microphone, unless the speech-to-text provider ends turns itself.
    smart_turn: bool | SmartTurnConfig | None = None
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    #: Remove Markdown from the answer, so that the bot does not read asterisks aloud.
    strip_markdown: bool = False
    #: Change the text of the answer before it is spoken.
    output_processors: Sequence[LLMOutputProcessor] = ()
    #: What the bot says when the agent fails: a sentence, or a function of the exception.
    on_agent_failure: str | Callable[[Exception], str] | None = None

    # ── Tools and phone calls ────────────────────────────────────────

    #: Addresses of MCP servers whose tools the agent may use: ``"stdio://..."``,
    #: ``"http://..."``, ``"https://..."`` or ``"sse://..."``.
    mcp_servers: Sequence[str] = ()
    #: A time limit for the agent alone, and whether an agent with ``run(text)`` may start
    #: before the caller's turn has surely ended.
    agent_runner: AgentRunnerConfig | None = None
    #: Lets the agent end or transfer the call: its tools call ``ctx.context.end_call()``,
    #: or ``ctx.deps.end_call()`` with PydanticAI. Pass the class ``SessionActions`` itself,
    #: and each call gets its own.
    session_actions: SessionActions | Callable[[], SessionActions] | None = None
    #: Carry out actions that you defined yourself. All callers of a server use the same
    #: objects, so make one that keeps the state of a call in ``per_session``.
    action_executors: Sequence[SessionActionExecutor] = ()
    telephony: TelephonyConfig | None = None

    # ── Afterwards ───────────────────────────────────────────────────

    #: What to keep of each conversation: nothing, a record in memory (``"light"``), or a
    #: record on disk that ``easycat list`` and ``easycat show`` can read (``"full"``).
    debug: Literal["off", "light", "full"] | DebugConfig = "light"
    #: Write a debug bundle of each conversation to this directory.
    record_to: str | Path | None = None
    #: Connect to the providers before the conversation, so that the first answer is fast.
    warmup: bool = True

    # ── Run it ───────────────────────────────────────────────────────

    def run(
        self,
        where: Word | LocalTransportConfig | ServerConfig = "local",
        *,
        per_session: PerSession | None = None,
        feedback: Literal["auto", "on", "off"] = "auto",
        dev: bool | None = None,
        **options: Any,
    ) -> None:
        """Run the bot until the conversation is over, or until Ctrl+C.

        ``where`` says how people reach it, and ``options`` are the settings of that place:
        ``app.run("browser", port=9000)`` is short for
        ``app.run(BrowserServerConfig(port=9000))``.

        ===============  ==================================  ==========================
        ``where``        what you get                        settings
        ===============  ==================================  ==========================
        "local"          your microphone and speakers        ``LocalTransportConfig``
        "text"           a chat in the terminal, no audio
        "browser"        a web page that talks to the bot    ``BrowserServerConfig``
        "websocket"      a server for your own client        ``WebSocketServerConfig``
        "webtransport"   the same over HTTP/3                ``WebTransportServerConfig``
        "twilio"         a Twilio phone number               ``TwilioServerConfig``
        "telnyx"         a Telnyx phone number               ``TelnyxServerConfig``
        ===============  ==================================  ==========================

        ``per_session(app, transport)`` runs once for each caller, before the conversation.
        Return ``app.replace(...)`` to change the bot for this caller, or make the session
        with ``app.session(transport)`` and return it, to subscribe to its events first.

        ``feedback`` prints what is said to the terminal, which ``"auto"`` does when you
        are watching. ``dev=True``, or ``EASYCAT_DEV=1``, opens the debugger in a browser.
        """
        from easycat._launch import runner
        from easycat._launch.places import find_place

        place = find_place(where, options)
        runner.run(self, place, per_session=per_session, feedback=feedback, dev=dev)

    async def serve(
        self,
        where: Word | LocalTransportConfig | ServerConfig = "local",
        *,
        per_session: PerSession | None = None,
        stop: asyncio.Event | None = None,
        feedback: Literal["auto", "on", "off"] = "auto",
        dev: bool | None = None,
        **options: Any,
    ) -> None:
        """Do what :meth:`run` does, inside an event loop that is already running.

        The program stays yours: ``serve`` handles no signals, sets up no logging and
        announces nothing. Set ``stop`` to end it. A server then takes no new callers, and
        lets the bot finish its sentence in each call before it hangs up.
        """
        from easycat._launch import runner
        from easycat._launch.places import find_place

        place = find_place(where, options)
        await runner.serve(
            self, place, per_session=per_session, stop=stop, feedback=feedback, dev=dev
        )

    def session(
        self,
        where: Literal["local", "text"] | LocalTransportConfig | Transport = "local",
        *,
        session_id: str | None = None,
    ) -> Session:
        """Make one conversation, to control it yourself or to use it in a server of yours.

        ``where`` is ``"local"``, ``"text"``, or the transport that connects the caller::

            async with app.session("text") as chat:
                print(await chat.send_text("Hello!"))

        The session has not started yet, so you can subscribe to its events first.
        ``await session.run()`` starts it and returns when the conversation is over.
        """
        from easycat._launch.places import find_connection
        from easycat._launch.sessions import new_session

        return new_session(self, find_connection(where), session_id=session_id)

    # ── Look before you run ──────────────────────────────────────────

    def check(
        self,
        where: Word | LocalTransportConfig | ServerConfig = "local",
        *,
        per_session: PerSession | None = None,
        **options: Any,
    ) -> AppCheck:
        """Find out what is missing to run there, without opening anything.

        ``print(app.check("browser"))`` shows the parts that will be used, and each key,
        extra or setting that is missing. :meth:`run` and :meth:`serve` check the same.
        """
        from easycat._launch.check import look_over
        from easycat._launch.places import find_place, word_for

        place = find_place(where, options)
        parts, problems = look_over(self, place, per_session)
        return AppCheck(
            where=word_for(place),
            parts=parts,
            problems=tuple(problem for problem in problems if not problem.is_warning),
            warnings=tuple(problem for problem in problems if problem.is_warning),
        )

    def replace(self, **changes: Any) -> VoiceApp:
        """Return a copy of this app with some settings changed."""
        return dataclasses.replace(self, **changes)


@dataclass(frozen=True)
class AppCheck:
    """What :meth:`VoiceApp.check` found. Print it to read it."""

    where: str
    #: The parts that will be used, by the setting that chooses each one.
    parts: Mapping[str, str]
    #: What stops the bot from running. ``problem.error`` says what to do about it.
    problems: tuple[Problem, ...]
    #: What makes it work less well.
    warnings: tuple[Problem, ...]

    @property
    def ok(self) -> bool:
        """Whether the bot can run."""
        return not self.problems

    def raise_for_problems(self) -> None:
        """Raise an :class:`~easycat.errors.EasyCatError` when something stops the bot."""
        raise_problems(self.problems, f"This bot cannot run in {self.where!r} yet:")

    def __str__(self) -> str:
        lines = [f"{self.where}: {'ready' if self.ok else 'not ready'}"]
        width = max(map(len, self.parts), default=0)
        lines += [f"  {name:<{width}}  {part}" for name, part in self.parts.items()]
        for title, problems in (("Problems:", self.problems), ("Warnings:", self.warnings)):
            if problems:
                lines += [title, *problem_lines(problems)]
        return "\n".join(lines)
