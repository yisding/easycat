"""The public face of one conversation, and the state its parts share."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Self, TypeVar, cast
from uuid import uuid4

from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.provider_errors import ProviderErrorEmitter
from easycat._internal.task_scope import RuntimeScope
from easycat.agents.base import AgentBridge
from easycat.agents.factory import auto_adapt_agent
from easycat.agents.runner import AgentRunner, inject_agent_runtime
from easycat.audio.dtmf_tones import DTMFToneConfig, DTMFTonePlayback
from easycat.audio.echo_cancellation import PassthroughAEC
from easycat.audio.noise_reduction import PassthroughNoiseReducer
from easycat.cancel import CancelToken
from easycat.events import Event, EventBus, EventHandler, EventSubscription
from easycat.journal.base import JournalView
from easycat.journal.records import JournalRecordKind
from easycat.providers import (
    RuntimeScopeBindable,
    is_active_provider,
    is_passthrough_provider,
    rollback_warmup_if_supported,
)
from easycat.session._action_runner import SessionActionRunner
from easycat.session._application_records import (
    application_record_data,
    application_record_tags,
    validate_application_record_name,
)
from easycat.session._caller_id import CallerIdState
from easycat.session._cancellation import TurnCancellation
from easycat.session._capture_consent import CaptureConsent
from easycat.session._components import SessionComponents, build_components
from easycat.session._debug_backends import SessionDebugBackends, recording_bundle_path
from easycat.session._dtmf_output import play_tones
from easycat.session._lifecycle import SessionLifecycle
from easycat.session._silent import NoopAgent, NoopSTT, NoopTransport, NoopTTS, NoopVAD
from easycat.session._telephony_facade import TelephonyFacade
from easycat.session._turn_context import TurnContext
from easycat.session._turn_lifecycle import TurnLifecycle
from easycat.session._types import _TM_TO_TURN_STATE, CallerIdExposure, SessionParts, TurnState
from easycat.session.actions import EndCallAction
from easycat.session.turn_manager import TurnManager, TurnManagerState
from easycat.telephony.call_identity import CallIdentity
from easycat.timeouts import TimeoutConfig

logger = logging.getLogger(__name__)
_HANG_UP_TIMEOUT_S = 10.0
_HANDLER_GRACE_S = 3.0
_EventT = TypeVar("_EventT", bound=Event)

_APPLICATION_TURN_ID_OMITTED = object()


def _ensure_bridge(agent: Any) -> AgentBridge:
    """Wrap an agent that has only ``async run(text) -> str`` in a bridge."""
    if isinstance(agent, AgentBridge):
        return agent
    return AgentRunner(agent)


def _call_optional_setter(provider: Any, setter: str, value: Any, *, if_refused: str) -> None:
    """Hand ``value`` to a provider that has ``setter``. A refusal costs one warning."""
    method = getattr(provider, setter, None)
    if not callable(method):
        return
    try:
        result = method(value)
        if inspect.isawaitable(result):
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError(f"{setter}() must be synchronous")
    except Exception:
        logger.warning(
            "Provider %r rejected %s(); %s", provider, setter, if_refused, exc_info=True
        )


class Session:
    """One voice conversation: a phone call, or a browser that connected.

    :meth:`VoiceApp.session` makes one. The work is done by the parts that
    ``_components`` builds; the package docstring says which does what.
    """

    # Set by ``easycat.session._build``. A session made of ready parts has none.
    _easycat_config: Any
    _data_dir: str | Path | None
    _emergency_export_unregister: Callable[[], None]

    def __init__(self, config: SessionParts) -> None:
        cfg = config
        self._config = cfg

        # ── Providers (silent stand-ins for missing ones) ────────
        self.stt = cfg.stt or NoopSTT()
        self.tts = cfg.tts or NoopTTS()
        self.vad = cfg.vad or NoopVAD()
        self.noise_reducer = cfg.noise_reducer or PassthroughNoiseReducer()
        self.echo_canceller = cfg.echo_canceller or PassthroughAEC()
        self.transport = cfg.transport or NoopTransport()

        # ── Agent ────────────────────────────────────────────────
        self._agent: AgentBridge = _ensure_bridge(
            auto_adapt_agent(cfg.agent) if cfg.agent else NoopAgent()
        )
        self._replaced_agents: list[AgentBridge] = []
        # For an agent URL that replaces the agent in mid-session.
        self._agent_model: str | None = None
        self._remote_agent_api_key: str | None = None
        # An agent that replaces this one gets the same tools.
        self._mcp_servers: tuple[str, ...] = tuple(cfg.mcp_servers)
        self._session_actions = cfg.session_actions
        self._inject_agent_runtime_config(self._agent)

        # ── Event bus + provider event-bus attach ────────────────
        self.event_bus = cfg.event_bus or EventBus()
        if self.event_bus._session_id is not None:
            raise ValueError(
                f"This EventBus already belongs to session {self.event_bus._session_id!r}. "
                "Give each session its own EventBus."
            )
        for provider in (
            self.stt,
            self.tts,
            self.vad,
            self.noise_reducer,
            self.echo_canceller,
            self.transport,
        ):
            _call_optional_setter(
                provider,
                "set_event_bus",
                self.event_bus,
                if_refused="this session does not see its events",
            )

        self._validate_providers(cfg)

        # ── Pipeline flags ───────────────────────────────────────
        self._enable_noise_reduction = cfg.enable_noise_reduction or is_active_provider(
            self.noise_reducer
        )
        self._enable_aec = is_active_provider(self.echo_canceller)
        self._enable_vad = cfg.enable_vad
        self._auto_turn_from_stt_final = cfg.auto_turn_from_stt_final
        self._audio_gate = cfg.audio_gate
        #: What is heard goes to no agent while this is set: a machine is on the line.
        self.agent_on_hold = False
        self._capture_consent = CaptureConsent(
            cfg.capture_audio, discard_held_audio=self._discard_held_audio
        )

        # ── Turn manager (single source of truth for turn state) ──
        self._turn_manager = cfg.turn_manager or TurnManager(
            self.event_bus,
            config=cfg.turn_taking,
        )

        # ── Reliability / observability config ───────────────────
        self._timeout_config = cfg.timeout_config or TimeoutConfig()
        self._bind_agent_timeout()
        self._journal = cfg.journal
        self._journal_view: JournalView | None = (
            JournalView(self._journal) if self._journal is not None else None
        )
        self._artifact_store = cfg.artifact_store
        self._record_to: Path | None = None
        self._record_to_exported = False
        if cfg.record_to is not None:
            if self._journal is None:
                logger.warning(
                    "record_to=%r requested but debug journaling is disabled; "
                    "set debug='light' or 'full' to enable recording.",
                    str(cfg.record_to),
                )
            else:
                self._record_to = Path(cfg.record_to)

        # ── Session-owned services ───────────────────────────────
        self._action_runner = SessionActionRunner(
            self, queue=cfg.session_actions, executors=cfg.action_executors
        )
        self._caller_id = CallerIdState(
            identity=cfg.call_identity,
            exposure=cfg.caller_id_exposure,
        )
        #: Do-Not-Call list: outbound calls check it before they dial, and an agent's
        #: tools change it with ``actions.add_to_dnc()``. Assign the same one to
        #: several sessions to share it.
        self.dnc_list = cfg.dnc_list
        self.telephony = TelephonyFacade(list(cfg.telephony_helpers))

        # ── Lifecycle / turn-pointer state ───────────────────────
        self._lifecycle = SessionLifecycle(self)
        self._cancellation = TurnCancellation(self)
        self._is_running = False
        self._stopping = False
        self._closed = False
        self._ended = asyncio.Event()
        self._event_subscriptions: list[EventSubscription] = []
        # Owns which turn is the current one; ``_turn`` below reads it.
        self._turn_lifecycle = TurnLifecycle()

        self.session_id = cfg.session_id or f"session-{uuid4().hex[:12]}"
        self._runtime_mode = cfg.runtime_mode
        self._runtime_supervisor = RuntimeSupervisor(capacity=1)
        self._runtime_scope = self._open_runtime_scope()
        self._turn_manager.bind_session(self.session_id)
        for event_producer in (self.transport, *cfg.telephony_helpers):
            _call_optional_setter(
                event_producer,
                "set_session_id",
                self.session_id,
                if_refused="its events may lack correlation",
            )

        # ── Assemble collaborators ───────────────────────────────
        try:
            self._unpack(build_components(self, cfg))
        except BaseException:
            # The bus can outlive this session, and must not keep its parts alive.
            self._unsubscribe_session_event_handlers()
            raise
        self._debug_backends = SessionDebugBackends(
            journal=self._journal,
            journal_view=self._journal_view,
            artifact_store=self._artifact_store,
            journal_sink=self._journal_sink,
        )
        self.event_bus._session_id = self.session_id

    def _open_runtime_scope(self) -> RuntimeScope:
        """Make the scope that owns every task of this session, its providers' included."""
        scope = RuntimeScope.create_root(
            name="session",
            root_id=f"session:{self.session_id}",
            supervisor=self._runtime_supervisor,
            survivor_capacity=1,
        )
        for role, speech in (("stt", self.stt), ("tts", self.tts)):
            if isinstance(speech, ProviderErrorEmitter):
                speech._attach_provider_event_scope(scope, name=f"{role}-provider-events")
        for scope_name, provider in (
            ("transport-runtime", self.transport),
            ("stt-provider-runtime", self.stt),
            ("tts-provider-runtime", self.tts),
        ):
            if isinstance(provider, RuntimeScopeBindable):
                provider.set_runtime_scope(scope, name=scope_name)
        return scope

    def _unpack(self, components: SessionComponents) -> None:
        """Assign the assembled collaborators to private fields of the same names."""
        self._run_ctx = components.run_ctx
        self._no_turn = components.no_turn
        self._journal_sink = components.journal_sink
        self._warmup = components.warmup
        self._outbound_queue = components.outbound_queue
        self._agent_stage = components.agent_stage
        self._echo_reference = components.echo_reference
        self._audio_input = components.audio_input
        self._audio_output = components.audio_output
        self._stt_committer = components.stt_committer
        self._tts_scheduler = components.tts_scheduler
        self._preemptive = components.preemptive
        self._spoken_reply = components.spoken_reply
        self._application_turns = components.application_turns
        self._turn_start = components.turn_start
        self._turn_runner = components.turn_runner
        self._greeting = components.greeting

    def _validate_providers(self, cfg: SessionParts) -> None:
        """Refuse to talk through silent stand-ins. A text session has nothing else."""
        if cfg.runtime_mode == "text_session":
            return
        noops = []
        if is_passthrough_provider(self.stt):
            noops.append("stt")
        if is_passthrough_provider(self.tts):
            noops.append("tts")
        if cfg.enable_vad and is_passthrough_provider(self.vad):
            noops.append("vad")
        if cfg.enable_noise_reduction and is_passthrough_provider(self.noise_reducer):
            logger.warning(
                "Noise reduction is enabled but the configured noise_reducer is a "
                "passthrough (no real backend); audio will pass through unchanged. "
                "Install RNNoise with: uv add 'easycat[rnnoise]'. From the "
                "EasyCat repo, use: uv sync --extra rnnoise --group dev. Set "
                "NoiseReducerConfig(fallback_policy='error') to fail loudly instead."
            )
        if is_passthrough_provider(self.transport):
            noops.append("transport")
        if noops:
            raise ValueError(
                "A session needs real (non-noop) implementations of: " + ", ".join(noops)
            )

    # ── Start and stop ──────────────────────────────────────────────

    async def run(self) -> None:
        """Start the session, wait until the conversation is over, then stop.

        The whole life of one conversation inside your own event loop::

            session = app.session(transport)
            await session.run()

        Returns when the caller leaves, when the bot ends the call, or when
        another task calls :meth:`stop`. The stop is the graceful one, also when
        the task running this is cancelled: a reply in progress is finished
        first. A session that does not stop that way is stopped by force. The
        session is released if it fails to start, too.
        """
        try:
            await self.start()
            await self.wait_ended()
        finally:
            try:
                await self.stop()
            except Exception:
                logger.warning("Session %s is stopped by force", self.session_id, exc_info=True)
                await self.stop(force=True)

    async def __aenter__(self) -> Self:
        """Enter an ``async with session:`` block.

        Starts the session when it has not been started already. Use it to do
        something of your own while the call lasts; :meth:`run` is enough when
        there is nothing else to do.
        """
        if self._runtime_mode != "text_session" and not self._is_running and not self._closed:
            try:
                await self.start()
            except BaseException:
                await self.stop(force=True)  # Close the journal and the providers.
                raise
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Exit the context manager, tearing the session down cleanly."""
        await self.stop(force=True)

    async def start(self) -> None:
        """Warm up the providers, connect the transport and begin to listen."""
        await self._lifecycle.start()

    async def stop(self, *, force: bool = False) -> None:
        """Stop the session and release live backend resources.

        By default the bot first finishes the reply or application prompt in progress,
        within a time limit. Speech the caller has not finished is discarded.
        ``force=True`` cancels all of it, for when the reply does not matter or a
        graceful stop hangs on a provider.

        ``async with session:`` calls this for you on exit.
        """
        await self._lifecycle.stop(force=force)

    async def end_call(self, *, reason: str = "") -> None:
        """Hang up now, and stop the session.

        An agent's tools use :meth:`SessionActions.end_call` instead, which lets the bot
        finish its reply first. When the phone provider refuses to hang up, stopping the
        session still closes the audio stream.
        """
        try:
            async with asyncio.timeout(_HANG_UP_TIMEOUT_S):
                await self._action_runner.execute(EndCallAction(reason=reason))
        except TimeoutError:
            logger.error("The phone provider did not answer the request to hang up")
        await self._stt_committer.wait_for_handlers(_HANDLER_GRACE_S)
        await self.stop()

    async def wait_ended(self) -> None:
        """Wait until the conversation is over.

        Returns when the caller leaves (the transport delivers no more audio),
        when the bot ends the call, or when :meth:`stop` has finished. While a
        :meth:`stop` is letting the bot finish its sentence, the conversation is
        not over yet. A text session has no caller to leave; it ends by
        :meth:`stop`.

        When only the caller has left, the session still has to be stopped.
        Leaving ``async with session:`` does that, and :meth:`run` is the two
        together.
        """
        await self._ended.wait()

    @property
    def is_running(self) -> bool:
        return self._is_running

    def _raise_if_stopped(self) -> None:
        if self._closed:
            raise RuntimeError("Session has been stopped")
        if self._stopping:
            raise RuntimeError("Session is stopping")

    # ── Take part in the conversation ───────────────────────────────

    async def send_text(self, text: str) -> str:
        """Send text input and return the agent response.

        Only a text session can do this: ``app.session("text")``. It has no audio
        pipeline and calls the agent directly.
        """
        if self._runtime_mode != "text_session":
            raise RuntimeError(
                "send_text() needs a text session, and this one talks. "
                'Make one with app.session("text").'
            )
        self._raise_if_stopped()
        with self._lifecycle.active_for_one_call():
            return await self._application_turns.send_text(
                text,
                admit=lambda: not self._closed and not self._stopping,
            )

    async def prompt_agent(
        self,
        text: str,
        *,
        role: Literal["system", "user"] = "system",
        speak: bool = True,
    ) -> str:
        """Run an application-initiated agent turn and optionally speak it."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        if role not in ("system", "user"):
            raise ValueError("role must be 'system' or 'user'")
        if not isinstance(speak, bool):
            raise TypeError("speak must be a bool")
        self._raise_if_stopped()
        if speak and self._runtime_mode == "text_session":
            raise RuntimeError("speak=True needs a session with audio, not a text session")
        if speak and not self._is_running:
            raise RuntimeError("Session must be started before speak=True")
        if self._turn is not None or self._turn_manager.state != TurnManagerState.IDLE:
            await self.cancel_turn()
        self._raise_if_stopped()
        with self._lifecycle.active_for_one_call():
            return await self._application_turns.prompt_agent(
                text.strip(),
                role=role,
                speak=speak,
                admit=lambda: not self._closed and not self._stopping,
            )

    async def start_turn(self) -> None:
        """Manually start a user turn (push-to-talk mode)."""
        self._raise_if_stopped()
        if not self._is_running:
            raise RuntimeError("Session is not running")
        await self._turn_manager.start_turn()

    async def end_turn(self) -> None:
        """Manually end the current user turn (push-to-talk mode)."""
        self._raise_if_stopped()
        await self._turn_manager.end_turn()

    async def play_dtmf_tones(
        self,
        digits: str,
        *,
        inter_digit_delay_ms: int = 0,
        tone_config: DTMFToneConfig | None = None,
        fence_timeout_s: float = 10.0,
        should_continue: Callable[[], bool] | None = None,
    ) -> DTMFTonePlayback:
        """Play DTMF key presses as in-band audio tones on the live stream.

        Renders ITU-T Q.23 dual tones for *digits* (``0-9 * # A-D``, plus
        ``w``/``W`` pauses of 0.5 s/1 s) and sends them through the outbound
        audio path after any queued bot speech, without ending the media
        stream. On transports with protected playback (Twilio Media Streams)
        a barge-in ``clear`` cannot cut the key sequence; cancelling the
        caller does not truncate it either.

        Returns once the tone frames were accepted. Await
        :meth:`DTMFTonePlayback.wait` to learn whether the far end played
        them (``"played"``, ``"timeout"``, ``"disconnected"``, or
        ``"estimated"`` when the transport cannot acknowledge playback).

        *should_continue*, when given, is a synchronous predicate checked
        after rendering, after queued speech has drained and after the
        playout fence. If it returns ``False`` before the first tone frame is
        sent, nothing is sent and
        :class:`~easycat.audio.dtmf_tones.DTMFPlaybackCancelled` (a
        :class:`RuntimeError`) is raised. Once a frame is sent the burst
        finishes regardless. On a transport that names its media stream
        (Twilio's ``streamSid``), the burst is bound to the stream active when
        this method is called and is called off the same way if a replacement
        stream becomes active, or the stream cannot be identified, before the
        first tone frame.

        Raises:
            RuntimeError: The session is not running, is stopping or closed,
                runs in ``text_session`` mode, the transport rejected a tone
                frame, or the call was awaited from an ``AudioOut``/``Error``
                handler running on the outbound send path (the burst would
                wait for the send lock that handler's task holds). From such
                a handler, schedule the follow-up burst instead:
                ``asyncio.create_task(session.play_dtmf_tones(...))``.
            ValueError: *digits*, *inter_digit_delay_ms* or *fence_timeout_s*
                is invalid. Error messages never echo the digits.
            TypeError: An argument has the wrong type.
        """
        return await play_tones(
            self,
            digits,
            inter_digit_delay_ms=inter_digit_delay_ms,
            tone_config=tone_config,
            fence_timeout_s=fence_timeout_s,
            should_continue=should_continue,
        )

    async def synthesize_bypass(self, text: str) -> None:
        """Speak ``text`` even while the classification gate is closed."""
        await self._tts_scheduler.synthesize_bypass(text)

    async def replay_gated_audio(self, events: list[Any]) -> None:
        """Play TTS audio that the classification gate held back."""
        await self._audio_output.gated_replay(events)

    async def await_playout(self) -> None:
        """Wait until the caller has heard everything the bot has said so far."""
        await self._audio_output.await_playout(None, still_wanted=lambda: True)

    # ── Interrupt the bot ───────────────────────────────────────────

    async def silence_bot(self) -> None:
        """Stop whatever the bot is saying or about to say. It goes on listening."""
        await self._cancellation.silence_bot()

    async def cut_off_speech(self) -> None:
        """Stop the sound of the bot. A reply that the agent still works on is spoken."""
        await self._cancellation.cut_off_speech()

    async def cancel_turn(self, *, barge_in: bool = False) -> None:
        """Cancel the active turn: silence the bot, and drop its reply."""
        await self._cancellation.cancel_turn(barge_in=barge_in)

    async def cancel_tts_playback(self) -> None:
        """Silence the bot, and let the agent finish its answer unheard."""
        await self._cancellation.cancel_tts_playback()

    async def reset_state(self) -> None:
        """Cancel everything and return to idle/listening state.

        Also clears agent conversation history if the agent supports it.
        """
        await self._cancellation.reset_state()

    # ── The agent and the caller ────────────────────────────────────

    @property
    def agent(self) -> AgentBridge:
        """The agent of this conversation, as the bridge EasyCat talks to.

        Assign any agent that :class:`VoiceApp` accepts to replace it in mid-session.
        """
        return self._agent

    @agent.setter
    def agent(self, value: Any) -> None:
        previous_agent = self._agent
        if value is None:
            self._agent = _ensure_bridge(NoopAgent())
        else:
            adapted = auto_adapt_agent(value, model=self._agent_model)
            if isinstance(previous_agent, AgentRunner) and not isinstance(adapted, AgentRunner):
                adapted = AgentRunner(adapted, previous_agent._config)
            self._agent = _ensure_bridge(adapted)
            self._inject_agent_runtime_config(self._agent)
        self._bind_agent_timeout()
        if previous_agent is not self._agent:
            self._replaced_agents.append(previous_agent)
        self._agent_stage.set_provider(self._agent)

    async def _release_replaced_agents(self) -> None:
        """Close what agents swapped out through ``agent`` still hold open.

        The caller may have moved such an agent to another session, so it is
        left reusable rather than closed for good.
        """
        while self._replaced_agents:
            try:
                await rollback_warmup_if_supported(self._replaced_agents.pop())
            except Exception:
                logger.warning("Error releasing a replaced agent during stop", exc_info=True)

    def _bind_agent_timeout(self) -> None:
        """Let a runner without a timeout of its own follow ``agent_timeout``."""
        if isinstance(self._agent, AgentRunner):
            self._agent.follow_session_timeout(self._timeout_config.agent_timeout)

    def _inject_agent_runtime_config(self, agent: Any) -> None:
        """Give ``agent`` the session's MCP servers and actions, and a URL its model and key."""
        inject_agent_runtime(
            agent,
            mcp_servers=self._mcp_servers,
            agent_model=self._agent_model,
            remote_agent_api_key=self._remote_agent_api_key,
            session_actions=self._session_actions,
        )

    @property
    def call_identity(self) -> CallIdentity | None:
        """Who is calling whom, once a phone call is connected or placed.

        ``None`` when :attr:`caller_id_exposure` is ``"off"``; EasyCat's own
        Do-Not-Call check still sees the number then.
        """
        return self._caller_id.identity

    @call_identity.setter
    def call_identity(self, value: CallIdentity | None) -> None:
        self._caller_id.identity = value

    @property
    def caller_id_exposure(self) -> CallerIdExposure:
        """Exposure policy for :attr:`call_identity`."""
        return self._caller_id.exposure

    @caller_id_exposure.setter
    def caller_id_exposure(self, value: CallerIdExposure) -> None:
        self._caller_id.exposure = value

    def set_audio_capture_enabled(self, enabled: bool | None) -> None:
        """Pause/resume audio capture, or clear the runtime override with ``None``."""
        self._capture_consent.override(enabled)

    def _discard_held_audio(self) -> None:
        """Forget audio that was heard while its capture was off."""
        self._turn_manager.discard_buffered_audio()
        self._echo_reference.discard_played()

    # ── Events and the journal ──────────────────────────────────────

    def on(
        self,
        event_type: type[_EventT] | tuple[type[_EventT], ...],
        handler: Callable[[_EventT], None | Awaitable[None]],
    ) -> EventSubscription:
        """Call ``handler`` with each event of a type, or of any type in a tuple.

        ``session.on(Event, handler)`` receives every event. The handler may be
        sync or async, and it runs on the loop that moves the audio, so keep it
        short. Stop listening with ``unsubscribe()`` on the returned object.
        """
        return self.event_bus.subscribe(event_type, cast(EventHandler, handler))

    def _subscribe_owned(self, event_type: type, handler: EventHandler) -> EventSubscription:
        """Subscribe a handler of the session's own. ``stop()`` removes it."""
        subscription = self.event_bus.subscribe(event_type, handler)
        self._event_subscriptions.append(subscription)
        return subscription

    def _subscribe_owned_reserved(
        self, event_type: type, handler: EventHandler
    ) -> EventSubscription:
        """Like ``_subscribe_owned``, but ahead of every other handler."""
        subscription = self.event_bus._subscribe_reserved(event_type, handler)
        self._event_subscriptions.append(subscription)
        return subscription

    def _unsubscribe_session_event_handlers(self) -> None:
        """Release every handler installed and owned by this Session."""
        subscriptions, self._event_subscriptions = self._event_subscriptions, []
        for subscription in subscriptions:
            subscription.unsubscribe()

    @property
    def journal(self) -> JournalView | None:
        """A read-only view of the journal. Still readable after a clean stop."""
        return self._journal_view

    def record(
        self,
        name: str,
        *,
        data: dict[str, Any],
        turn_id: str | None = _APPLICATION_TURN_ID_OMITTED,  # type: ignore[assignment]
        tags: object = frozenset(),
    ) -> None:
        """Append an application event to the live session journal.

        The name must start with ``app.``. The data is redacted like EasyCat's own
        records. Read it back through :attr:`journal`.
        """
        self._raise_if_stopped()
        validate_application_record_name(name)
        snapshot = application_record_data(data)
        frozen_tags = application_record_tags(tags)
        inherit_turn_id = turn_id is _APPLICATION_TURN_ID_OMITTED
        names_a_turn = isinstance(turn_id, str) and turn_id.strip()
        if not (inherit_turn_id or turn_id is None or names_a_turn):
            raise ValueError("Application journal record turn_id must be non-empty or None")
        sequence = self._journal_sink.append_record(
            name=name,
            kind=JournalRecordKind.EVENT,
            turn_id=None if inherit_turn_id else turn_id,
            data=snapshot,
            tags=frozen_tags,
            inherit_turn_id=inherit_turn_id,
        )
        if sequence is not None and sequence < 0:
            raise RuntimeError("Application journal record could not be written")

    def _journal_turn_id(self, turn_id: str | None = None) -> str | None:
        if turn_id is not None:
            return turn_id
        if self._turn is not None:
            return self._turn.id
        return None

    def export_debug_bundle(
        self,
        path: str,
        *,
        overwrite: bool = False,
    ) -> None:
        """Write what happened so far to a file that ``easycat replay`` reads.

        Works while the session runs and after a clean stop.
        """
        from easycat.bundles.export import export_debug_bundle

        export_debug_bundle(self, path, overwrite=overwrite)

    def _record_debug_bundle(self) -> None:
        """Export the bundle that ``record_to`` asks for, once."""
        record_to = self._record_to
        if record_to is None or self._record_to_exported:
            return
        self._record_to_exported = True
        try:
            record_to.mkdir(parents=True, exist_ok=True)
            path = recording_bundle_path(record_to, self.session_id)
            self.export_debug_bundle(str(path))
            logger.info("Recorded debug bundle to %s", path)
        except Exception:
            logger.exception("Failed to record debug bundle to %s", record_to)

    # ── The current turn ────────────────────────────────────────────

    @property
    def turn_state(self) -> TurnState:
        """Whether the session listens, thinks or speaks right now."""
        return _TM_TO_TURN_STATE.get(self._turn_manager.state, TurnState.IDLE)

    @property
    def _turn(self) -> TurnContext | None:
        """The turn in progress, or ``None`` between turns."""
        return self._turn_lifecycle.current

    @_turn.setter
    def _turn(self, turn: TurnContext | None) -> None:
        if turn is None:
            self._turn_lifecycle.clear_identity()
        else:
            self._turn_lifecycle.publish_identity(turn)

    def _active_turn(self) -> TurnContext | None:
        """The turn that events belong to now, which is stricter than ``_turn``.

        Behind a closed classification gate ``_turn`` outlives the turn manager's
        return to IDLE, for its playback marks. New events do not belong to it.
        """
        if self._turn and self._turn_manager.state != TurnManagerState.IDLE:
            return self._turn
        return None

    def _begin_turn(
        self,
        turn_id: str,
        cancel_token: CancelToken | None = None,
    ) -> TurnContext:
        """Create and install a turn context without advancing the turn manager."""
        if not turn_id.strip():
            raise ValueError("turn_id must be a non-empty string")
        turn = TurnContext(turn_id=turn_id, cancel_token=cancel_token or CancelToken())
        self._turn_lifecycle.publish_identity(turn)
        return turn

    def _with_correlation(self, event: Any) -> Any:
        """Attach session/turn identifiers to events when supported."""
        if not hasattr(event, "session_id") and not hasattr(event, "turn_id"):
            return event
        kwargs: dict[str, Any] = {}
        if hasattr(event, "session_id") and getattr(event, "session_id", None) is None:
            kwargs["session_id"] = self.session_id
        if hasattr(event, "turn_id") and getattr(event, "turn_id", None) is None:
            active_turn = self._active_turn()
            kwargs["turn_id"] = active_turn.id if active_turn else None
        return replace(event, **kwargs) if kwargs else event

    async def _emit(self, event: Any) -> None:
        await self.event_bus.emit(self._with_correlation(event))

    @property
    def _is_gated(self) -> bool:
        """Whether the classification gate is currently buffering TTS audio."""
        return self._audio_gate is not None and self._audio_gate()
