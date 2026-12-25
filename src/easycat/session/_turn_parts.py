"""What the classes that run a turn work with."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from easycat._internal.task_scope import RuntimeScope
    from easycat.events import EventBus
    from easycat.session._audio_input import AudioInput
    from easycat.session._journal_sink import SessionJournalSink
    from easycat.session._run_context import RunContext
    from easycat.session._stages.agent import AgentStage
    from easycat.session._stages.stt import STTStage
    from easycat.session._stt_committer import STTCommitter
    from easycat.session._tts_scheduler import TTSScheduler
    from easycat.session._turn_context import TurnHandle
    from easycat.session._types import SessionParts
    from easycat.session._wiring import SessionWiringContext
    from easycat.session.turn_manager import TurnManager
    from easycat.timeouts import TimeoutConfig


@dataclass(frozen=True)
class TurnParts:
    """Everything ``TurnStart``, ``PreemptiveReply``, ``SpokenReply``,
    ``ApplicationTurns`` and ``TurnRunner`` need. Each takes from it what it uses.
    """

    wiring: SessionWiringContext
    config: SessionParts
    session_id: str
    turn: TurnHandle
    turn_manager: TurnManager
    stt: STTCommitter
    stt_stage: STTStage
    agent_stage: AgentStage
    tts: TTSScheduler
    audio_input: AudioInput
    event_bus: EventBus
    run_ctx: RunContext
    runtime_scope: RuntimeScope
    timeout_config: TimeoutConfig
    journal_sink: SessionJournalSink
    journal_enabled: bool
