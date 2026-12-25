"""Session types: the agent protocol, the policies, and :class:`SessionParts`."""

from __future__ import annotations

import enum
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, cast, runtime_checkable

from easycat.audio.queue import BoundedAudioQueue
from easycat.errors import EasyConfigError
from easycat.events import EventBus
from easycat.providers import (
    EchoCanceller,
    NoiseReducer,
    STTProvider,
    Transport,
    TTSProvider,
    VADProvider,
)
from easycat.session.actions import SessionActionExecutor, SessionActions
from easycat.session.turn_manager import TurnManager, TurnManagerState, TurnTakingConfig
from easycat.telephony.call_identity import CallIdentity
from easycat.text.processors import LLMOutputProcessor
from easycat.timeouts import TimeoutConfig

if TYPE_CHECKING:
    from easycat.journal.artifacts import ArtifactStore
    from easycat.journal.base import ExecutionJournal
    from easycat.telephony.compliance import DNCStore

# ── Agent protocol (lightweight — agent adapters provide real implementations) ──


@runtime_checkable
class Agent(Protocol):
    """Minimal agent interface: receive text, produce text."""

    async def run(self, text: str) -> str: ...


@runtime_checkable
class SessionHelper(Protocol):
    """Lifecycle-managed session helper component."""

    def start(self) -> None: ...

    def stop(self) -> None: ...


SUPERVISOR_STREAM_COHORT = "supervisor-streams"
"""Task cohort of the supervisor listeners, which a graceful stop lets finish first."""


# ── Turn state ─────────────────────────────────────────────────────


class TurnState(enum.Enum):
    IDLE = "idle"
    LISTENING = "listening"
    PROCESSING = "processing"
    BOT_SPEAKING = "bot_speaking"


# ── Policies ───────────────────────────────────────────────────────


CallerIdExposure = Literal["off", "system_message", "tools_only"]

_CALLER_ID_EXPOSURES = frozenset({"off", "system_message", "tools_only"})
_JOURNAL_DETAILS = frozenset({"off", "light", "full"})
_INTERRUPTION_MODES = frozenset({"truncate", "message"})
_RUNTIME_MODES = frozenset({"chained_pipeline", "text_session"})
_JOURNAL_REDACTIONS = frozenset({"secrets", "pii"})


def _validate_policy(name: str, value: object, allowed: frozenset[str]) -> str:
    """Return a validated string policy or raise with an actionable message."""
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"Invalid {name}={value!r}. Must be one of {sorted(allowed)}.")
    return value


def _validate_caller_id_exposure(value: object) -> CallerIdExposure:
    """Validate the privacy boundary shared by config and live Session state."""
    return cast(
        CallerIdExposure,
        _validate_policy("caller_id_exposure", value, _CALLER_ID_EXPOSURES),
    )


# Mapping from TurnManagerState to the Session-level TurnState.
_TM_TO_TURN_STATE: dict[TurnManagerState, TurnState] = {
    TurnManagerState.IDLE: TurnState.IDLE,
    TurnManagerState.USER_SPEAKING: TurnState.LISTENING,
    TurnManagerState.USER_PAUSED: TurnState.LISTENING,
    TurnManagerState.PROCESSING: TurnState.PROCESSING,
    TurnManagerState.BOT_SPEAKING: TurnState.BOT_SPEAKING,
}


# ── Session parts ─────────────────────────────────────────


@dataclass
class SessionParts:
    """The live objects and decided values a :class:`Session` is assembled from.

    ``stt``, ``tts``, ``transport`` and the rest are built providers, not the
    names and config objects an app is described with. ``_build`` makes them from the
    settings of a :class:`VoiceApp`.
    """

    stt: STTProvider | None = None
    tts: TTSProvider | None = None
    vad: VADProvider | None = None
    noise_reducer: NoiseReducer | None = None
    echo_canceller: EchoCanceller | None = None
    transport: Transport | None = None
    agent: Agent | None = None
    event_bus: EventBus | None = None
    turn_manager: TurnManager | None = None
    turn_taking: TurnTakingConfig | None = None
    timeout_config: TimeoutConfig | None = None
    journal: ExecutionJournal | None = None
    artifact_store: ArtifactStore | None = None
    # ``light`` leaves out the records and artifacts of each audio frame.
    journal_detail: Literal["off", "light", "full"] = "full"
    warmup: bool = True
    # The directory in which stop() saves a bundle, if there is a journal.
    record_to: str | Path | None = None
    session_id: str | None = None
    # The audio on its way to the caller. By default a full queue refuses new
    # chunks. ``DropPolicy.BLOCK`` makes the TTS wait instead. ``DROP_OLDEST``
    # would make the caller hear the reply jump forward.
    outbound_queue: BoundedAudioQueue | None = None
    telephony_helpers: Sequence[SessionHelper] = ()
    audio_gate: Callable[[], bool] | None = None

    # Pipeline flags
    enable_noise_reduction: bool = False
    enable_vad: bool = True
    # STT finals end the turns; an enabled VAD then only detects barge-in.
    auto_turn_from_stt_final: bool = False
    # Keep about one frame per second of what the echo canceller subtracts,
    # so that the debugger can line it up with the microphone.
    capture_aec_reference: bool = False
    strip_markdown: bool = False
    output_processors: Sequence[LLMOutputProcessor] = ()
    on_agent_failure: str | Callable[[Exception], str] | None = None

    # What the agent learns of an interruption: "truncate" shortens its reply to
    # what was heard, and works with every model. "message" adds a message about
    # it, for models that take a system message in the middle.
    interruption_mode: Literal["truncate", "message"] = "truncate"
    # How far what the caller hears is behind what was sent.
    interruption_latency_compensation_ms: int = 0
    # If the last playback mark is older than this, count audio that was sent
    # after it as heard too, but no more than the cap below.
    interruption_ack_stale_ms: int = 500
    interruption_ack_tail_cap_ms: int = 500

    session_actions: SessionActions | None = None
    action_executors: Sequence[SessionActionExecutor] = ()

    runtime_mode: Literal["chained_pipeline", "text_session"] = "chained_pipeline"

    # For the agent, which reads them from ``RecorderContext.mcp_servers``.
    mcp_servers: tuple[str, ...] = ()

    # The numbers that must not be called.
    dnc_list: DNCStore | None = None

    # What the bot says first, once. With ``None`` it speaks only after the
    # caller has. ``greet_on_start`` speaks it when the session starts and a
    # client is connected; without it, on the first
    # :class:`~easycat.events.CallAnswered`, which is what a phone needs.
    greeting: str | None = None
    greet_on_start: bool = False

    # Who is on the phone. A transport or a placed call fills it in.
    # "system_message" tells the agent the number, "tools_only" only its tools
    # (``session.call_identity``), and "off" neither.
    call_identity: CallIdentity | None = None
    caller_id_exposure: CallerIdExposure = "tools_only"

    capture_audio: bool | Callable[[], bool] = True
    journal_redaction: Literal["secrets", "pii"] = "secrets"

    def __post_init__(self) -> None:
        _validate_policy("journal_detail", self.journal_detail, _JOURNAL_DETAILS)
        _validate_policy("interruption_mode", self.interruption_mode, _INTERRUPTION_MODES)
        _validate_policy("runtime_mode", self.runtime_mode, _RUNTIME_MODES)
        _validate_caller_id_exposure(self.caller_id_exposure)
        _validate_policy("journal_redaction", self.journal_redaction, _JOURNAL_REDACTIONS)
        self._validate_required_collaborators()

    def _validate_required_collaborators(self) -> None:
        missing: list[str] = []
        if self.runtime_mode == "chained_pipeline":
            if self.agent is None:
                missing.append("agent")
            for name in ("stt", "tts", "transport"):
                if getattr(self, name) is None:
                    missing.append(name)
            if self.enable_vad and self.vad is None:
                missing.append("vad")
        if missing:
            raise EasyConfigError(
                f"A session with runtime_mode={self.runtime_mode!r} requires: "
                f"{', '.join(missing)}. Use VoiceApp(agent).session(...), which makes them."
            )
